import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

from naos_web import format
from naos_web.client import Row

Kind = Literal["all", "api", "runner", "errors"]
Check = Callable[[Any], bool]
Detail = Callable[[Row], str]


def _text(value: Any) -> bool:
    return isinstance(value, str)


def _maybe_text(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _maybe_count(value: Any) -> bool:
    return value is None or _count(value)


def _maybe_code(value: Any) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool))


def _flag(value: Any) -> bool:
    return isinstance(value, bool)


def _names(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(name, str) for name in value)


def _maybe_names(value: Any) -> bool:
    return value is None or _names(value)


def _one_of(*choices: str) -> Check:
    return lambda value: value in choices


@dataclass(frozen=True)
class Schema:
    fields: dict[str, Check]
    detail: Detail
    error: Callable[[Row], bool] = lambda data: False
    optional: frozenset[str] = frozenset()


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _entries(count: int) -> str:
    return "1 entry" if count == 1 else f"{count} entries"


def _joined(*parts: str | None) -> str:
    return " \u00b7 ".join(part for part in parts if part)


def _vm(row: Row) -> str:
    return str(row.get("vm_id") or "")


def _none(row: Row) -> str:
    return ""


def _data(detail: Callable[[Row], str]) -> Detail:
    return lambda row: detail(row["data"])


def _reason(data: Row) -> str:
    return str(data["reason"])


def _created(data: Row) -> str:
    profile = f"profile {data['profile']}" if data.get("profile") else None
    return _joined(data.get("workspace") or format.DASH, profile)


def _transition(data: Row) -> str:
    return _joined(f"{data['from']} \u2192 {data['to']}", data["reason"])


def _credentials(data: Row) -> str:
    ttl = f"ttl {format.coarse(data['ttl'])}" if "ttl" in data else None
    return _joined(_plural(len(data["names"]), "name"), ttl)


def _diff(data: Row) -> str:
    return _joined(
        _entries(data["entries"]),
        f"{data['rejected']} rejected",
        f"{data['sensitive']} sensitive",
        f"merge {data['policy']}",
        "decided" if data["decided"] else None,
    )


def _checkpoint(data: Row) -> str:
    return f"checkpoint {data['seq']}"


def _checkpoint_reported(data: Row) -> str:
    return _joined(
        _checkpoint(data),
        _diff(data),
        f"{data['skipped_before']} left out before" if data["skipped_before"] else None,
    )


def _merged(data: Row) -> str:
    counts = [f"{data[name]} {name.replace('_', ' ')}" for name in MERGE_COUNTS if name in data]
    return _joined(data["outcome"], *counts, _plural(data["conflicts"], "conflict"))


def _decided(data: Row) -> str:
    return _joined(_plural(data["paths"], "path"), _plural(data["resolutions"], "resolution"))


def _applied(data: Row) -> str:
    return _joined(
        f"{data['applied']} applied",
        f"{data['backed_up']} backed up",
        f"{data['exported']} exported",
    )


def _viewed(data: Row) -> str:
    return f"read {data['path']}"


def _typing(data: Row) -> str:
    return _joined(f"keyboard taken by the {data['view']}", _direct(data))


def _direct(data: Row) -> str | None:
    return "naos-cli, straight from the runner" if data.get("mode") == "direct" else None


def _direct_set(data: Row) -> str:
    if not data["enabled"]:
        return "direct console off"
    return f"direct console on {data['address']}:{data['port']}"


def _network(data: Row) -> str:
    return _joined(f"{data['protocol']} {data['host']}", f"rule {data['rule']}", data.get("reason"))


def _shell(data: Row) -> str:
    return _joined(f"{data['capability']} {data['path']}", data.get("reason"))


def _mcp_call(data: Row) -> str:
    decision, rule = data["decision"], data["rule"]
    return _joined(
        f"{data['server']}/{data['tool']} {data['resource']}".rstrip(),
        decision if rule == "none" else f"{decision} by rule {rule}",
        f"{data['duration_ms']}ms",
    )


def _model_call(data: Row) -> str:
    return _joined(
        f"{data['provider']}/{data['model']}",
        data["decision"],
        f"{data['input_tokens']}\u2192{data['output_tokens']} tokens",
        f"{data['duration_ms']}ms",
    )


MERGE_COUNTS = ("applied", "skipped", "exported", "backed_up")
NETWORK: dict[str, Check] = {"protocol": _text, "host": _text, "rule": _text}
SHELL: dict[str, Check] = {"capability": _text, "path": _text}


# The run-scoped events of both writers, keyed as the API stores them: a runner's
# run_id and vm_id are lifted into columns. Optional fields are the ones a row may lack.
def _registered(data: Row) -> str:
    hexes = str(data["digest"]).removeprefix("sha256:")
    return f"{data['version']} \u00b7 sha256:{hexes[:8]}\u2026{hexes[-4:]}"


def _until(at: int | None) -> str:
    return "never" if at is None else datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M UTC")


def _re_dated(data: Row) -> str:
    return _joined(data["name"], f"{_until(data['from'])} \u2192 {_until(data['to'])}")


def _moved(data: Row) -> str:
    shown = [data[end] or "not mounted" for end in ("from", "to")]
    return _joined(data["name"], " \u2192 ".join(shown))


def _delete_refused(data: Row) -> str:
    held = f"held by {_plural(len(data['held_by']), 'run')}"
    return _joined(data["name"], f"named by {data['named_by']}", held)


def _policy_changed(data: Row) -> str:
    held = data["to"] or f"edited for this run \u00b7 {str(data['digest'])[:8]}\u2026"
    return _joined(data["kind"], f"{data['from'] or 'none'} \u2192 {held}")


PROFILE: dict[str, Check] = {"profile_id": _text, "name": _text}


def _branch(data: Row) -> str:
    code = data["exit_code"]
    exited = None if code is None else f"exit {code}"
    return _joined(data["profile"], f"{str(data['key'])[:12]}\u2026", data["status"], exited)


SECRET: dict[str, Check] = {"name": _text}
USER: dict[str, Check] = {"user_id": _text, "name": _text}
GROUP: dict[str, Check] = {"group_id": _text, "name": _text}
MEMBER: dict[str, Check] = {"group_id": _text, "group": _text, "user_id": _text, "user": _text}


def _group(data: Row) -> str:
    renamed = f"{data['from']} \u2192 " if data.get("from") else ""
    features = data.get("features")
    granted = None if features is None else _plural(len(features), "feature")
    return _joined(f"{renamed}{data['name']}", granted)


def _asked(data: Row) -> str:
    if data["kind"] == "network":
        target = f"{data['protocol']}://{data['host']}"
    elif data["kind"] == "mcp":
        target = f"{data['server']} \u00b7 {data['tool'] or 'every tool'}"
    else:
        target = str(data["capability"])
    return _joined(str(data["grant_id"]), data["kind"], target)


def _allowed(data: Row) -> str:
    until = data["expires_at"]
    term = None if until is None else f"until {format.clock(until)}"
    return _joined(str(data["grant_id"]), data["kind"], str(data["mode"]), term)


GRANT: dict[str, Check] = {"grant_id": _text}
POLICY: dict[str, Check] = {"policy_id": _text, "kind": _text}
SERVER: dict[str, Check] = {"name": _text}

API: dict[str, Schema] = {
    "image_registered": Schema(
        {"image_id": _text, "version": _text, "digest": _text, "agents": _names, "tags": _names},
        _data(_registered),
        optional=frozenset({"agents", "tags"}),
    ),
    "image_deleted": Schema(
        {"image_id": _text, "version": _text, "digest": _text}, _data(_registered)
    ),
    "policy_created": Schema(POLICY, _data(lambda d: _joined(d["kind"], d["policy_id"]))),
    "policy_named": Schema(
        POLICY | {"name": _text}, _data(lambda d: _joined(d["kind"], d["name"]))
    ),
    "policy_deleted": Schema(
        POLICY | {"name": _maybe_text}, _data(lambda d: _joined(d["kind"], d["name"]))
    ),
    "mcp_server_registered": Schema(SERVER, _data(lambda d: str(d["name"]))),
    "mcp_server_updated": Schema(
        SERVER | {"fields": _names}, _data(lambda d: _joined(d["name"], ", ".join(d["fields"])))
    ),
    "mcp_server_disabled": Schema(
        SERVER | {"runs": _count},
        _data(lambda d: _joined(d["name"], f"taken from {_plural(d['runs'], 'pending run')}")),
    ),
    "mcp_server_enabled": Schema(SERVER, _data(lambda d: str(d["name"]))),
    "mcp_tools_listed": Schema(
        SERVER | {"tools": _count}, _data(lambda d: _joined(d["name"], _plural(d["tools"], "tool")))
    ),
    "a2a_agent_registered": Schema(SERVER, _data(lambda d: str(d["name"]))),
    "a2a_agent_updated": Schema(
        SERVER | {"fields": _names}, _data(lambda d: _joined(d["name"], ", ".join(d["fields"])))
    ),
    "a2a_agent_disabled": Schema(
        SERVER | {"runs": _count},
        _data(lambda d: _joined(d["name"], f"taken from {_plural(d['runs'], 'pending run')}")),
    ),
    "a2a_agent_enabled": Schema(SERVER, _data(lambda d: str(d["name"]))),
    "a2a_agent_card_fetched": Schema(
        SERVER | {"digest": _text}, _data(lambda d: _joined(d["name"], str(d["digest"])[:19]))
    ),
    "a2a_agent_card_pinned": Schema(
        SERVER | {"digest": _text}, _data(lambda d: _joined(d["name"], str(d["digest"])[:19]))
    ),
    "operator_credential_issued": Schema(
        {"expires_at": _count}, _data(lambda d: f"until {_until(d['expires_at'])}")
    ),
    "operator_logged_out": Schema({}, lambda row: "every credential ended"),
    "user_logged_in": Schema(
        {"expires_at": _count}, _data(lambda d: f"until {_until(d['expires_at'])}")
    ),
    "user_login_refused": Schema(
        {"reason": _one_of("password", "disabled")},
        _data(lambda d: "wrong password" if d["reason"] == "password" else "user disabled"),
    ),
    "user_password_changed": Schema({}, lambda row: "every other credential ended"),
    "user_created": Schema(USER, _data(lambda d: str(d["name"]))),
    "user_renamed": Schema(
        {"user_id": _text, "from": _text, "to": _text},
        _data(lambda d: f"{d['from']} \u2192 {d['to']}"),
    ),
    "user_deleted": Schema(USER, _data(lambda d: str(d["name"]))),
    "user_password_reset": Schema(USER, _data(lambda d: f"{d['name']} \u00b7 must change it")),
    "user_disabled": Schema(USER, _data(lambda d: str(d["name"]))),
    "user_enabled": Schema(USER, _data(lambda d: str(d["name"]))),
    "group_created": Schema(GROUP | {"features": _names}, _data(_group)),
    "group_changed": Schema(GROUP | {"features": _maybe_names, "from": _maybe_text}, _data(_group)),
    "group_deleted": Schema(GROUP, _data(lambda d: str(d["name"]))),
    "group_member_added": Schema(MEMBER, _data(lambda d: f"{d['user']} \u2192 {d['group']}")),
    "group_member_removed": Schema(MEMBER, _data(lambda d: f"{d['user']} \u2190 {d['group']}")),
    "profile_created": Schema(PROFILE, _data(lambda d: str(d["name"]))),
    "profile_updated": Schema(PROFILE, _data(lambda d: f"{d['name']} \u00b7 spec changed")),
    "profile_deleted": Schema(PROFILE, _data(lambda d: str(d["name"]))),
    "sandbox_profile_created": Schema(PROFILE, _data(lambda d: str(d["name"]))),
    "sandbox_profile_updated": Schema(PROFILE, _data(lambda d: f"{d['name']} \u00b7 spec changed")),
    "sandbox_profile_deleted": Schema(PROFILE, _data(lambda d: str(d["name"]))),
    "sandbox_branch_reported": Schema(
        {"key": _text, "status": _text, "profile": _text, "exit_code": _maybe_code},
        _data(_branch),
        lambda d: d["status"] == "failed",
    ),
    "sandbox_branch_deleted": Schema(
        {"key": _text, "profile": _text},
        _data(lambda d: _joined(d["profile"], f"{str(d['key'])[:12]}\u2026")),
    ),
    "secret_created": Schema(SECRET, _data(lambda d: str(d["name"]))),
    "secret_rotated": Schema(SECRET, _data(lambda d: f"{d['name']} \u00b7 value replaced")),
    "secret_expiry_changed": Schema(
        SECRET | {"from": _maybe_count, "to": _maybe_count}, _data(_re_dated)
    ),
    "secret_mount_changed": Schema(
        SECRET | {"from": _maybe_text, "to": _maybe_text}, _data(_moved)
    ),
    "secret_deleted": Schema(SECRET, _data(lambda d: str(d["name"]))),
    "secret_delete_refused": Schema(
        SECRET | {"named_by": _count, "held_by": _names}, _data(_delete_refused), lambda d: True
    ),
    "run_created": Schema(
        {"workspace": _maybe_text, "profile": _maybe_text},
        _data(_created),
        optional=frozenset({"workspace", "profile"}),
    ),
    "run_queued": Schema({"position": _count}, _data(lambda d: f"position {d['position']}")),
    "run_assigned": Schema(
        {"lease_id": _text, "slot": _count, "slots": _count},
        _data(lambda d: f"{d['lease_id']} \u00b7 slot {d['slot']} of {d['slots']}"),
    ),
    "run_transition": Schema(
        {"from": _text, "to": _text, "reason": _maybe_text},
        _data(_transition),
        lambda d: d["to"] == "FAILED",
    ),
    "run_stop_requested": Schema({"status": _text}, _data(lambda d: f"while {d['status']}")),
    "run_suspended": Schema({}, lambda row: "the vm pauses"),
    "run_resumed": Schema({}, lambda row: "the vm goes on"),
    "run_deleted": Schema(
        {"seq": _count, "status": _text}, _data(lambda d: f"#{d['seq']} {d['status']}")
    ),
    "policy_changed": Schema(
        {"kind": _text, "from": _maybe_text, "to": _maybe_text, "digest": _text},
        _data(_policy_changed),
    ),
    "waiting_rebound": Schema({"lease_id": _text}, _data(lambda d: str(d["lease_id"]))),
    "credentials_issued": Schema(
        {"names": _names, "ttl": _count}, _data(_credentials), optional=frozenset({"ttl"})
    ),
    "diff_reported": Schema(
        {
            "entries": _count,
            "rejected": _count,
            "sensitive": _count,
            "policy": _text,
            "decided": _flag,
        },
        _data(_diff),
    ),
    "merge_decided": Schema(
        {"paths": _count, "resolutions": _count},
        _data(_decided),
    ),
    "merge_reported": Schema(
        {
            "outcome": _one_of("applied", "conflict"),
            "applied": _count,
            "skipped": _count,
            "exported": _count,
            "backed_up": _count,
            "conflicts": _count,
        },
        _data(_merged),
        lambda d: d["outcome"] == "conflict",
        frozenset(MERGE_COUNTS),
    ),
    "merge_content_viewed": Schema({"path": _text, "index": _count}, _data(_viewed)),
    "checkpoint_requested": Schema({"seq": _count}, _data(_checkpoint)),
    "checkpoint_reported": Schema(
        {
            "seq": _count,
            "entries": _count,
            "rejected": _count,
            "sensitive": _count,
            "skipped_before": _count,
            "policy": _text,
            "decided": _flag,
        },
        _data(_checkpoint_reported),
    ),
    "checkpoint_decided": Schema(
        {"seq": _count, "paths": _count, "resolutions": _count},
        _data(lambda d: _joined(_checkpoint(d), _decided(d))),
    ),
    "checkpoint_merged": Schema(
        {
            "seq": _count,
            "outcome": _one_of("applied", "conflict"),
            "applied": _count,
            "skipped": _count,
            "exported": _count,
            "backed_up": _count,
            "conflicts": _count,
        },
        _data(lambda d: _joined(_checkpoint(d), _merged(d))),
        lambda d: d["outcome"] == "conflict",
        frozenset(MERGE_COUNTS),
    ),
    "checkpoint_rejected": Schema({"seq": _count}, _data(_checkpoint)),
    "checkpoint_cancelled": Schema(
        {"seq": _count, "status": _text},
        _data(lambda d: _joined(_checkpoint(d), f"while {d['status']}")),
    ),
    "checkpoint_failed": Schema(
        {"seq": _count, "reason": _text},
        _data(lambda d: _joined(_checkpoint(d), str(d["reason"]))),
        lambda d: True,
    ),
    "checkpoint_content_viewed": Schema(
        {"seq": _count, "path": _text, "index": _count},
        _data(lambda d: _joined(_checkpoint(d), _viewed(d))),
    ),
    "console_attached": Schema(
        {"mode": _one_of("direct")},
        _data(lambda d: _direct(d) or ""),
        optional=frozenset({"mode"}),
    ),
    "console_typing": Schema(
        {"view": _text, "mode": _one_of("direct")}, _data(_typing), optional=frozenset({"mode"})
    ),
    "a2a_run_task_sent": Schema(
        {"task_id": _text, "serving_run_id": _text, "peer": _text, "served": _text},
        _data(lambda d: _joined(f"{d['peer']} \u2192 {d['served']}", str(d["serving_run_id"]))),
    ),
    "a2a_run_task_taken": Schema(
        {"task_id": _text, "caller_run_id": _text},
        _data(lambda d: f"from {d['caller_run_id']}"),
    ),
    "a2a_run_task_ended": Schema(
        {"task_id": _text, "state": _text},
        _data(lambda d: str(d["state"])),
        lambda d: d["state"] == "failed",
    ),
    "browser_taken": Schema({}, lambda row: "the agent's browser calls wait"),
    "browser_handed_back": Schema({"reason": _text}, _data(lambda d: str(d["reason"]))),
    "runner_registered": Schema({}, lambda row: "enrollment token"),
    "direct_console_set": Schema(
        {"enabled": _flag, "address": _text, "port": _count}, _data(_direct_set)
    ),
    "runner_revoked": Schema({}, lambda row: "tokens refused, lease ended", lambda d: True),
    "runner_drained": Schema({}, lambda row: "takes no new run"),
    "lease_acquired": Schema({"lease_id": _text}, _data(lambda d: str(d["lease_id"]))),
    "lease_expired": Schema(
        {"lease_id": _text}, _data(lambda d: str(d["lease_id"])), lambda d: True
    ),
    "token_rotated": Schema({}, lambda row: "heartbeat past half the ttl"),
    "runner_events_refused": Schema(
        {"count": _count},
        _data(lambda d: f"{_plural(d['count'], 'event')} refused"),
        lambda d: True,
    ),
    "grant_refused": Schema(
        GRANT | {"code": _text},
        _data(lambda d: _joined(d["grant_id"], d["code"])),
        lambda d: True,
    ),
    "grant_allowed": Schema(
        GRANT
        | {"kind": _text, "mode": _one_of("once", "timed", "run"), "expires_at": _maybe_count},
        _data(_allowed),
    ),
    "grant_denied": Schema(GRANT, _data(lambda d: str(d["grant_id"]))),
    "grant_revoked": Schema(GRANT, _data(lambda d: str(d["grant_id"]))),
    "grant_expired": Schema(GRANT, _data(lambda d: str(d["grant_id"]))),
    "grant_settings_changed": Schema(
        {"window_minutes": _count, "was": _count},
        _data(lambda d: f"grant window {d['was']} \u2192 {d['window_minutes']} min"),
    ),
}

A2A_TASK: dict[str, Check] = {"peer": _text, "skill": _text, "task": _text}


def _task_state(state: object) -> str:
    return str(state).removeprefix("TASK_STATE_").lower()


RUNNER: dict[str, Schema] = {
    "runner_registered": Schema({"runner_id": _text}, _none),
    "runner_credentials_dropped": Schema(
        {"runner_id": _text}, lambda row: "token refused, registering again", lambda d: True
    ),
    "lease_fenced": Schema(
        {"vms": _count}, _data(lambda d: f"{_plural(d['vms'], 'VM')} destroyed"), lambda d: True
    ),
    "image_cached": Schema({"digest": _text}, _data(lambda d: str(d["digest"]))),
    "image_rejected": Schema(
        {"digest": _text, "reason": _text},
        _data(lambda d: _joined(d["digest"], d["reason"])),
        lambda d: True,
    ),
    "audit_dropped": Schema(
        {"dropped": _count}, _data(lambda d: f"{d['dropped']} dropped"), lambda d: True
    ),
    "run_claimed": Schema({}, _none),
    "run_failed": Schema({"reason": _text}, _data(_reason), lambda d: True),
    "orphan_destroyed": Schema({}, _vm),
    "vm_created": Schema({}, _vm),
    "vm_stopped": Schema({}, _vm),
    "vm_suspended": Schema({}, _vm),
    "vm_resumed": Schema({}, _vm),
    "vm_destroyed": Schema({}, _vm),
    "changes_archived": Schema({}, _vm),
    "console_attached": Schema({}, _vm),
    "workspace_shared": Schema({"mode": _one_of("ro", "rw")}, _data(lambda d: f"mode {d['mode']}")),
    "workspace_collected": Schema(
        {"entries": _count, "rejected": _count},
        _data(lambda d: _joined(_entries(d["entries"]), f"{d['rejected']} rejected")),
    ),
    "merge_conflict": Schema(
        {"conflicts": _count}, _data(lambda d: _plural(d["conflicts"], "conflict")), lambda d: True
    ),
    "merge_applied": Schema(
        {"applied": _count, "backed_up": _count, "exported": _count},
        _data(_applied),
    ),
    "checkpoint_frozen": Schema(
        {"seq": _count, "frozen_ms": _count},
        _data(lambda d: _joined(_checkpoint(d), f"workspace frozen {d['frozen_ms']}ms")),
    ),
    "checkpoint_collected": Schema(
        {"seq": _count, "entries": _count, "rejected": _count},
        _data(
            lambda d: _joined(_checkpoint(d), _entries(d["entries"]), f"{d['rejected']} rejected")
        ),
    ),
    "checkpoint_conflict": Schema(
        {"seq": _count, "conflicts": _count},
        _data(lambda d: _joined(_checkpoint(d), _plural(d["conflicts"], "conflict"))),
        lambda d: True,
    ),
    "checkpoint_applied": Schema(
        {"seq": _count, "applied": _count, "backed_up": _count, "exported": _count},
        _data(lambda d: _joined(_checkpoint(d), _applied(d))),
    ),
    "network_policy_configured": Schema({}, _none),
    "network_allowed": Schema(NETWORK, _data(_network)),
    "network_denied": Schema(NETWORK | {"reason": _text}, _data(_network), lambda d: True),
    "shell_policy_configured": Schema({}, _none),
    "shell_allowed": Schema(SHELL, _data(_shell)),
    "shell_denied": Schema(SHELL | {"reason": _text}, _data(_shell), lambda d: True),
    "mcp_attached": Schema({}, _none),
    "secret_mounted": Schema({"name": _text}, _data(lambda d: str(d["name"]))),
    "secret_file_read": Schema(
        {"name": _text}, _data(lambda d: f"{d['name']} \u00b7 mounted file opened")
    ),
    "secret_read": Schema(
        {"name": _text, "decision": _one_of("allow", "deny")},
        _data(lambda d: f"{d['name']} \u00b7 {d['decision']}"),
        lambda d: d["decision"] == "deny",
    ),
    "mcp_rejected": Schema({"reason": _text}, _data(_reason), lambda d: True),
    "mcp_policy_configured": Schema({}, _none),
    "mcp_credentials_updated": Schema({"names": _text}, _data(lambda d: str(d["names"]))),
    "mcp_call": Schema(
        {
            "server": _text,
            "tool": _text,
            "resource": _text,
            "decision": _one_of("allow", "deny"),
            "duration_ms": _count,
            "category": _text,
            "rule": _text,
        },
        _data(_mcp_call),
        lambda d: d["decision"] == "deny",
    ),
    "grant_requested": Schema(
        GRANT
        | {
            "kind": _one_of("network", "mcp", "shell"),
            "protocol": _maybe_text,
            "host": _maybe_text,
            "server": _maybe_text,
            "tool": _maybe_text,
            "capability": _maybe_text,
            "reason": _text,
        },
        _data(_asked),
    ),
    "grant_used": Schema(GRANT, _data(lambda d: str(d["grant_id"]))),
    "model_policy_configured": Schema({}, _none),
    "model_attached": Schema({}, _none),
    "model_rejected": Schema({"reason": _text}, _data(_reason), lambda d: True),
    "model_call": Schema(
        {
            "provider": _text,
            "model": _text,
            "input_tokens": _count,
            "output_tokens": _count,
            "decision": _one_of("allow", "deny"),
            "duration_ms": _count,
            "category": _text,
        },
        _data(_model_call),
        lambda d: d["decision"] == "deny",
    ),
    "a2a_policy_configured": Schema({}, _none),
    "a2a_task_sent": Schema(
        A2A_TASK, _data(lambda d: _joined(f"{d['peer']}/{d['skill']}", str(d["task"])))
    ),
    "a2a_task_ended": Schema(
        A2A_TASK | {"state": _text},
        _data(lambda d: _joined(f"{d['peer']}/{d['skill']}", _task_state(d["state"]))),
        lambda d: _task_state(d["state"]) in ("failed", "rejected"),
    ),
    "sandbox_started": Schema({"sandbox": _text}, _data(lambda d: str(d["sandbox"]))),
    "sandbox_stopped": Schema({"sandbox": _text}, _data(lambda d: str(d["sandbox"]))),
    "sandbox_failed": Schema(
        {"sandbox": _text, "reason": _text},
        _data(lambda d: _joined(str(d["sandbox"]), str(d["reason"]))),
        lambda d: True,
    ),
    "browser_started": Schema({}, _none),
    "browser_stopped": Schema({}, _none),
    "browser_failed": Schema({"reason": _text}, _data(lambda d: str(d["reason"])), lambda d: True),
}

SCHEMAS = {"api": API, "runner": RUNNER}
ACTORS = frozenset({"operator", "runner", "system"})


@dataclass(frozen=True)
class LogRow:
    time: str
    kind: str
    event: str
    actor: str
    detail: str
    error: bool
    refused: bool


def clock(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%H:%M:%S")


PERSON = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


# An operator event names the user it was made under; one from before logins had none.
def actor(row: Row, runners: dict[str, str] | None = None) -> str:
    if row["actor"] not in ACTORS:
        return "unknown"
    if row["actor"] == "operator":
        user = row.get("user")
        return user if isinstance(user, str) and PERSON.fullmatch(user) else "operator"
    if row["actor"] != "runner" or runners is None:
        return str(row["actor"])
    runner_id = row["runner_id"]
    return f"runner:{runners.get(runner_id) or runner_id or 'unknown'}"


def _refusal(row: Row, schema: Schema | None) -> str | None:
    if schema is None:
        return "unknown event"
    if row["actor"] not in ACTORS:
        return "unknown actor"
    data = row["data"] if isinstance(row["data"], dict) else {}
    extra = sorted(set(data) - set(schema.fields))
    if extra:
        return f"unexpected field {extra[0]}"
    for name, check in schema.fields.items():
        if name not in data:
            if name in schema.optional:
                continue
            return f"missing field {name}"
        if not check(data[name]):
            return f"field {name} has the wrong type"
    return None


def refusal(row: Row) -> str | None:
    return _refusal(row, SCHEMAS.get(str(row["source"]), {}).get(row["event"]))


# Whatever the renderer cannot vouch for is shown as refused, never as the text it carried.
def log_row(row: Row, runners: dict[str, str]) -> LogRow:
    source = str(row["source"])
    schema = SCHEMAS.get(source, {}).get(row["event"])
    refusal = _refusal(row, schema)
    if schema is None or refusal is not None:
        return LogRow(
            time=clock(row["at"]),
            kind=source if source in SCHEMAS else "unknown",
            event=row["event"] if schema is not None else "unknown event",
            actor=actor(row, runners),
            detail=f"refused: {refusal}",
            error=True,
            refused=True,
        )
    return LogRow(
        time=clock(row["at"]),
        kind=source,
        event=row["event"],
        actor=actor(row, runners),
        detail=schema.detail(row),
        error=schema.error(row["data"]),
        refused=False,
    )


def log_rows(events: list[Row], runners: dict[str, str], kind: Kind) -> list[LogRow]:
    rows = [log_row(event, runners) for event in events]
    if kind == "errors":
        return [row for row in rows if row.error]
    if kind in SCHEMAS:
        return [row for row in rows if row.kind == kind]
    return rows


Scope = Literal["all", "lease", "token", "runs", "errors"]
SCOPES: tuple[tuple[Scope, str], ...] = (
    ("all", "All"),
    ("lease", "Lease"),
    ("token", "Token"),
    ("runs", "Runs"),
    ("errors", "Errors"),
)
LEASE_EVENTS = frozenset(
    {"lease_acquired", "lease_expired", "lease_fenced", "waiting_rebound", "runner_drained"}
)
TOKEN_EVENTS = frozenset(
    {
        "runner_registered",
        "runner_revoked",
        "runner_credentials_dropped",
        "token_rotated",
        "credentials_issued",
        "mcp_credentials_updated",
    }
)


@dataclass(frozen=True)
class RunnerAuditRow:
    time: str
    event: str
    run_id: str | None
    run: str
    actor: str
    detail: str
    error: bool
    refused: bool


def _in_scope(row: Row, logged: LogRow, scope: Scope) -> bool:
    if scope == "lease":
        return row["event"] in LEASE_EVENTS
    if scope == "token":
        return row["event"] in TOKEN_EVENTS
    if scope == "runs":
        return bool(row.get("run_id"))
    if scope == "errors":
        return logged.error
    return True


# A day-old entry reads better as an age than as a clock time without a date.
def _when(at: int, now: int) -> str:
    return clock(at) if now - at < format.DAY else format.ago(at, now)


def _audit_row(row: Row, logged: LogRow, seqs: dict[str, int], now: int) -> RunnerAuditRow:
    run_id = row.get("run_id")
    return RunnerAuditRow(
        time=_when(row["at"], now),
        event=logged.event,
        run_id=run_id if run_id in seqs else None,
        run=f"#{seqs[run_id]}" if run_id in seqs else (run_id or format.DASH),
        actor=actor(row),
        detail=logged.detail,
        error=logged.error,
        refused=logged.refused,
    )


def runner_audit(
    events: list[Row], seqs: dict[str, int], scope: Scope, run: str | None, now: int
) -> list[RunnerAuditRow]:
    rows = []
    for row in events:
        if run and row.get("run_id") != run:
            continue
        logged = log_row(row, {})
        if _in_scope(row, logged, scope):
            rows.append(_audit_row(row, logged, seqs, now))
    return rows


ImageScope = Literal["all", "registered", "runs", "errors"]
IMAGE_SCOPES: tuple[tuple[ImageScope, str], ...] = (
    ("all", "All"),
    ("registered", "Registered"),
    ("runs", "Runs"),
    ("errors", "Errors"),
)


def _in_image_scope(row: Row, logged: LogRow, scope: ImageScope) -> bool:
    if scope == "registered":
        return bool(row["event"] == "image_registered")
    if scope == "runs":
        return bool(row.get("run_id"))
    if scope == "errors":
        return logged.error
    return True


def image_audit(
    events: list[Row], seqs: dict[str, int], scope: ImageScope, now: int
) -> list[RunnerAuditRow]:
    rows = []
    for row in events:
        logged = log_row(row, {})
        if _in_image_scope(row, logged, scope):
            rows.append(_audit_row(row, logged, seqs, now))
    return rows


ProfileScope = Literal["all", "profile", "runs", "errors"]
PROFILE_SCOPES: tuple[tuple[ProfileScope, str], ...] = (
    ("all", "All"),
    ("profile", "Profile"),
    ("runs", "Runs"),
    ("errors", "Errors"),
)


def _in_profile_scope(row: Row, logged: LogRow, scope: ProfileScope) -> bool:
    if scope == "profile":
        return str(row["event"]).startswith("profile_")
    if scope == "runs":
        return bool(row.get("run_id"))
    if scope == "errors":
        return logged.error
    return True


def profile_audit(
    events: list[Row], seqs: dict[str, int], scope: ProfileScope, now: int
) -> list[RunnerAuditRow]:
    rows = []
    for row in events:
        logged = log_row(row, {})
        if _in_profile_scope(row, logged, scope):
            rows.append(_audit_row(row, logged, seqs, now))
    return rows


SecretScope = Literal["all", "changes", "issued", "reads"]
SECRET_SCOPES: tuple[tuple[SecretScope, str], ...] = (
    ("all", "All"),
    ("changes", "Changes"),
    ("issued", "Issued"),
    ("reads", "Reads"),
)


SECRET_ISSUED = frozenset({"credentials_issued", "secret_mounted"})
SECRET_READS = frozenset({"secret_read", "secret_file_read"})


def _in_secret_scope(row: Row, scope: SecretScope) -> bool:
    event = str(row["event"])
    if scope == "issued":
        return event in SECRET_ISSUED
    if scope == "reads":
        return event in SECRET_READS
    if scope == "changes":
        return event.startswith("secret_") and event not in SECRET_ISSUED | SECRET_READS
    return True


def _issued_with(data: Row) -> str:
    others = len(data["names"]) - 1
    ttl = f"ttl {data['ttl']}s" if "ttl" in data else None
    return _joined(f"with {_plural(others, 'other')}" if others else "alone", ttl)


# On the secret's own tab its name is the heading, so a detail says only what happened.
def secret_audit(
    events: list[Row], seqs: dict[str, int], scope: SecretScope, name: str, now: int
) -> list[RunnerAuditRow]:
    rows = []
    for row in events:
        if not _in_secret_scope(row, scope):
            continue
        logged = log_row(row, {})
        shown = _audit_row(row, logged, seqs, now)
        if not logged.refused:
            issued = row["event"] == "credentials_issued"
            detail = (
                _issued_with(row["data"])
                if issued
                else logged.detail.removeprefix(f"{name} \u00b7 ")
            )
            shown = replace(shown, detail=detail)
        rows.append(shown)
    return rows
