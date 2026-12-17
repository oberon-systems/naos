mod spool;

use std::io;
use std::sync::OnceLock;
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use crate::libs::ids::random_hex;
use crate::libs::runtime::LocalVm;

pub use spool::Spool;

static SPOOL: OnceLock<Spool> = OnceLock::new();

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Event {
    pub id: String,
    pub at: u64,
    pub event: String,
    #[serde(flatten)]
    pub fields: Map<String, Value>,
}

impl Event {
    pub fn new(event: &str, fields: Map<String, Value>) -> io::Result<Self> {
        let at = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |since| since.as_secs());
        Ok(Self {
            id: format!("evt_{}", random_hex(16)?),
            at,
            event: event.into(),
            fields: capped(fields),
        })
    }
}

/// Text fields cut to the lengths the API takes, so no guest-fed value can make it refuse an event.
fn capped(mut fields: Map<String, Value>) -> Map<String, Value> {
    for (name, value) in &mut fields {
        let limit = match name.as_str() {
            "reason" | "names" => 500,
            "resource" | "path" => 4096,
            _ => 256,
        };
        if let Value::String(text) = value {
            if let Some((cut, _)) = text.char_indices().nth(limit) {
                text.truncate(cut);
            }
        }
    }
    fields
}

pub fn install(spool: Spool) {
    let _ = SPOOL.set(spool);
}

/// The run id of gates that serve no Run: the tools listing of the policy editor, which the API
/// records itself. The API would refuse their events as foreign.
pub const NO_RUN: &str = "";

fn emit(event: &str, fields: Map<String, Value>) {
    let Some(spool) = SPOOL.get() else {
        return;
    };
    if fields.get("run_id").and_then(Value::as_str) == Some(NO_RUN) {
        return;
    }
    if let Err(err) = Event::new(event, fields).and_then(|built| spool.append(&built)) {
        tracing::error!(error = %err, event, "audit event could not be spooled");
    }
}

macro_rules! audit {
    ($level:ident, $event:literal $(, $field:ident = $value:expr)* $(,)?) => {{
        tracing::$level!(target: "audit", event = $event $(, $field = $value)*);
        emit(
            $event,
            Map::from_iter([$((stringify!($field).to_owned(), serde_json::json!($value))),*]),
        );
    }};
}

pub fn registered(runner_id: &str) {
    audit!(info, "runner_registered", runner_id = runner_id);
}

pub fn credentials_dropped(runner_id: &str) {
    audit!(warn, "runner_credentials_dropped", runner_id = runner_id);
}

pub fn run_claimed(run_id: &str) {
    audit!(info, "run_claimed", run_id = run_id);
}

pub fn run_failed(run_id: &str, reason: &str) {
    audit!(warn, "run_failed", run_id = run_id, reason = reason);
}

pub fn orphan_destroyed(vm: &LocalVm) {
    audit!(
        warn,
        "orphan_destroyed",
        vm_id = vm.vm_id.as_str(),
        run_id = vm.run_id.as_str()
    );
}

pub fn lease_fenced(vms: usize) {
    audit!(error, "lease_fenced", vms = vms);
}

pub fn image_cached(digest: &str) {
    audit!(info, "image_cached", digest = digest);
}

pub fn image_rejected(digest: &str, reason: &str) {
    audit!(warn, "image_rejected", digest = digest, reason = reason);
}

pub fn vm_created(vm_id: &str, run_id: &str) {
    audit!(info, "vm_created", vm_id = vm_id, run_id = run_id);
}

pub fn vm_stopped(vm_id: &str, run_id: &str) {
    audit!(info, "vm_stopped", vm_id = vm_id, run_id = run_id);
}

pub fn vm_suspended(vm_id: &str, run_id: &str) {
    audit!(info, "vm_suspended", vm_id = vm_id, run_id = run_id);
}

pub fn vm_resumed(vm_id: &str, run_id: &str) {
    audit!(info, "vm_resumed", vm_id = vm_id, run_id = run_id);
}

pub fn workspace_shared(run_id: &str, mode: &str) {
    audit!(info, "workspace_shared", run_id = run_id, mode = mode);
}

pub fn workspace_collected(run_id: &str, entries: usize, rejected: usize) {
    audit!(
        info,
        "workspace_collected",
        run_id = run_id,
        entries = entries,
        rejected = rejected
    );
}

pub fn merge_conflict(run_id: &str, conflicts: usize) {
    audit!(
        warn,
        "merge_conflict",
        run_id = run_id,
        conflicts = conflicts
    );
}

pub fn merge_applied(run_id: &str, applied: usize, backed_up: usize, exported: usize) {
    audit!(
        info,
        "merge_applied",
        run_id = run_id,
        applied = applied,
        backed_up = backed_up,
        exported = exported
    );
}

/// How long the guest's writes to its workspace stood still while the copy was started.
pub fn checkpoint_frozen(run_id: &str, seq: u64, frozen_ms: u128) {
    audit!(
        info,
        "checkpoint_frozen",
        run_id = run_id,
        seq = seq,
        frozen_ms = u64::try_from(frozen_ms).unwrap_or(u64::MAX)
    );
}

pub fn checkpoint_collected(run_id: &str, seq: u64, entries: usize, rejected: usize) {
    audit!(
        info,
        "checkpoint_collected",
        run_id = run_id,
        seq = seq,
        entries = entries,
        rejected = rejected
    );
}

pub fn checkpoint_conflict(run_id: &str, seq: u64, conflicts: usize) {
    audit!(
        warn,
        "checkpoint_conflict",
        run_id = run_id,
        seq = seq,
        conflicts = conflicts
    );
}

pub fn checkpoint_applied(
    run_id: &str,
    seq: u64,
    applied: usize,
    backed_up: usize,
    exported: usize,
) {
    audit!(
        info,
        "checkpoint_applied",
        run_id = run_id,
        seq = seq,
        applied = applied,
        backed_up = backed_up,
        exported = exported
    );
}

pub fn changes_archived(vm_id: &str, run_id: &str) {
    audit!(info, "changes_archived", vm_id = vm_id, run_id = run_id);
}

pub fn vm_destroyed(vm_id: &str, run_id: &str) {
    audit!(info, "vm_destroyed", vm_id = vm_id, run_id = run_id);
}

/// Unlike every other event this one fails its caller, since an attach the spool lost goes unseen.
pub fn console_attached(spool: &Spool, vm_id: &str, run_id: &str) -> io::Result<()> {
    tracing::warn!(target: "audit", event = "console_attached", vm_id, run_id);
    let fields = Map::from_iter([
        ("vm_id".to_owned(), Value::from(vm_id)),
        ("run_id".to_owned(), Value::from(run_id)),
    ]);
    spool.append(&Event::new("console_attached", fields)?)
}

pub fn network_policy_configured(run_id: &str) {
    audit!(info, "network_policy_configured", run_id = run_id);
}

pub fn network_allowed(run_id: &str, protocol: &str, host: &str, rule: &str) {
    audit!(
        info,
        "network_allowed",
        run_id = run_id,
        protocol = protocol,
        host = host,
        rule = rule
    );
}

// The host and scheme are the destination: a full URL can carry userinfo, which is a credential.
pub fn network_denied(run_id: &str, protocol: &str, host: &str, rule: &str, reason: &str) {
    audit!(
        warn,
        "network_denied",
        run_id = run_id,
        protocol = protocol,
        host = host,
        rule = rule,
        reason = reason
    );
}

pub fn shell_policy_configured(run_id: &str) {
    audit!(info, "shell_policy_configured", run_id = run_id);
}

// The guest path is what the agent asked for; the host path behind it is the host's layout.
pub fn shell_allowed(run_id: &str, capability: &str, path: &str) {
    audit!(
        info,
        "shell_allowed",
        run_id = run_id,
        capability = capability,
        path = path
    );
}

pub fn shell_denied(run_id: &str, capability: &str, path: &str, reason: &str) {
    audit!(
        warn,
        "shell_denied",
        run_id = run_id,
        capability = capability,
        path = path,
        reason = reason
    );
}

pub fn mcp_attached(run_id: &str) {
    audit!(info, "mcp_attached", run_id = run_id);
}

pub fn mcp_rejected(run_id: &str, reason: &str) {
    audit!(warn, "mcp_rejected", run_id = run_id, reason = reason);
}

pub fn mcp_policy_configured(run_id: &str) {
    audit!(info, "mcp_policy_configured", run_id = run_id);
}

// Only the secret names, which the policy document already carries.
pub fn mcp_credentials_updated(run_id: &str, names: &str) {
    audit!(
        info,
        "mcp_credentials_updated",
        run_id = run_id,
        names = names
    );
}

pub fn secret_mounted(run_id: &str, name: &str) {
    audit!(info, "secret_mounted", run_id = run_id, name = name);
}

pub fn secret_file_read(run_id: &str, name: &str) {
    audit!(info, "secret_file_read", run_id = run_id, name = name);
}

// The agent's words reach the operator as they are, cut and without control characters.
pub fn grant_requested(
    run_id: &str,
    grant_id: &str,
    kind: &str,
    target: [&Option<String>; 5],
    reason: &str,
) {
    let [protocol, host, server, tool, capability] = target.map(Option::as_deref);
    audit!(
        info,
        "grant_requested",
        run_id = run_id,
        grant_id = grant_id,
        kind = kind,
        protocol = protocol,
        host = host,
        server = server,
        tool = tool,
        capability = capability,
        reason = reason
    );
}

pub fn grant_used(run_id: &str, grant_id: &str) {
    audit!(info, "grant_used", run_id = run_id, grant_id = grant_id);
}

// Only the name of a secret is ever logged.
pub fn secret_read(run_id: &str, name: &str, decision: &str) {
    audit!(
        info,
        "secret_read",
        run_id = run_id,
        name = name,
        decision = decision
    );
}

// Arguments are not logged: a header or body may carry a secret. The resource is the policy prefix that matched.
#[allow(clippy::too_many_arguments)]
pub fn mcp_call(
    run_id: &str,
    server: &str,
    tool: &str,
    resource: &str,
    decision: &str,
    duration_ms: u64,
    category: &str,
    rule: &str,
) {
    audit!(
        info,
        "mcp_call",
        run_id = run_id,
        server = server,
        tool = tool,
        resource = resource,
        decision = decision,
        duration_ms = duration_ms,
        category = category,
        rule = rule
    );
}

pub fn a2a_policy_configured(run_id: &str) {
    audit!(info, "a2a_policy_configured", run_id = run_id);
}

pub fn a2a_task_sent(run_id: &str, peer: &str, skill: &str, task: &str) {
    audit!(
        info,
        "a2a_task_sent",
        run_id = run_id,
        peer = peer,
        skill = skill,
        task = task
    );
}

pub fn a2a_task_ended(run_id: &str, peer: &str, skill: &str, task: &str, state: &str) {
    audit!(
        info,
        "a2a_task_ended",
        run_id = run_id,
        peer = peer,
        skill = skill,
        task = task,
        state = state
    );
}

pub fn sandbox_started(run_id: &str, sandbox: &str) {
    audit!(info, "sandbox_started", run_id = run_id, sandbox = sandbox);
}

pub fn sandbox_stopped(run_id: &str, sandbox: &str) {
    audit!(info, "sandbox_stopped", run_id = run_id, sandbox = sandbox);
}

pub fn sandbox_failed(run_id: &str, sandbox: &str, reason: &str) {
    audit!(
        warn,
        "sandbox_failed",
        run_id = run_id,
        sandbox = sandbox,
        reason = reason
    );
}

pub fn browser_started(run_id: &str) {
    audit!(info, "browser_started", run_id = run_id);
}

pub fn browser_stopped(run_id: &str) {
    audit!(info, "browser_stopped", run_id = run_id);
}

pub fn browser_failed(run_id: &str, reason: &str) {
    audit!(warn, "browser_failed", run_id = run_id, reason = reason);
}

pub fn model_policy_configured(run_id: &str) {
    audit!(info, "model_policy_configured", run_id = run_id);
}

pub fn model_attached(run_id: &str) {
    audit!(info, "model_attached", run_id = run_id);
}

pub fn model_rejected(run_id: &str, reason: &str) {
    audit!(warn, "model_rejected", run_id = run_id, reason = reason);
}

// Prompts, completions and keys never reach this line: only who answered and what it cost.
#[allow(clippy::too_many_arguments)]
pub fn model_call(
    run_id: &str,
    provider: &str,
    model: &str,
    input_tokens: u64,
    output_tokens: u64,
    decision: &str,
    duration_ms: u64,
    category: &str,
) {
    audit!(
        info,
        "model_call",
        run_id = run_id,
        provider = provider,
        model = model,
        input_tokens = input_tokens,
        output_tokens = output_tokens,
        decision = decision,
        duration_ms = duration_ms,
        category = category
    );
}

#[cfg(test)]
mod tests;
