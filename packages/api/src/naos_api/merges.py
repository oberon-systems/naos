from bisect import bisect_left
from collections.abc import Mapping, Sequence
from typing import Any

from sqlmodel import Session, col, select, update

from naos_api import audit, runners, runs
from naos_api.errors import InvalidTransitionError, MergeError, NotFoundError
from naos_api.lifecycle import CheckpointStatus, RunStatus
from naos_api.models import Lease, Merge, Run, RunCheckpoint
from naos_api.spec import RunSpec

S = RunStatus
REJECTED = "rejected"
FILE = "file"


def live(entries: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [entry for entry in entries if entry["change"] != REJECTED]


# An entry left out before waits for the operator like a sensitive one, so always never takes it.
def policy_decision(policy: str, entries: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    changed = live(entries)
    if policy == "never":
        return {"paths": [], "resolutions": {}}
    held = any(entry.get("sensitive") or entry.get("skipped_before") for entry in changed)
    if policy == "always" and not held:
        return {"paths": sorted({entry["path"] for entry in changed}), "resolutions": {}}
    return None


IDENTITY = ("change", "kind", "sha256", "mode", "target", "from")


def _identity(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(entry.get(key) for key in IDENTITY)


def flag_skipped(
    session: Session, run_id: str, entries: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Marks what an earlier checkpoint of the Run left out and the agent has not touched since."""
    left: dict[str, tuple[Any, ...] | None] = {}
    closed = (CheckpointStatus.APPLIED, CheckpointStatus.REJECTED)
    earlier = session.exec(
        select(RunCheckpoint)
        .where(col(RunCheckpoint.run_id) == run_id, col(RunCheckpoint.status).in_(closed))
        .order_by(col(RunCheckpoint.seq))
    ).all()
    for checkpoint in earlier:
        applied = set((checkpoint.report or {}).get("applied", []))
        for entry in live(checkpoint.entries or []):
            left[entry["path"]] = None if entry["path"] in applied else _identity(entry)
    flagged: list[dict[str, Any]] = []
    for entry in entries:
        was = left.get(entry["path"])
        same = entry["change"] != REJECTED and was is not None and was == _identity(entry)
        flagged.append({**entry, "skipped_before": True} if same else dict(entry))
    return flagged


def get_merge(session: Session, run_id: str) -> Merge:
    merge = session.get(Merge, run_id)
    if merge is None:
        raise NotFoundError(f"run {run_id} has no collected diff", code="merge_not_found")
    return merge


# Recorded before a byte travels, with the path and never the bytes; answers the
# runner that holds the Run's changes.
def viewed(session: Session, run_id: str, index: int) -> str:
    run = runs.get_run(session, run_id)
    entries = get_merge(session, run_id).entries
    if not 0 <= index < len(entries):
        raise NotFoundError(f"run {run_id} has no entry {index}", code="entry_not_found")
    entry = entries[index]
    if entry["kind"] != FILE or entry["change"] == REJECTED:
        raise MergeError(f"{entry['path']} has no content", code="entry_no_content")
    # the lease outlives its expiry as a row, so a merged Run still names its runner
    lease = session.get(Lease, run.lease_id) if run.lease_id else None
    if lease is None:
        raise NotFoundError(f"run {run_id} has no runner", code="run_no_runner")
    audit.record(
        session,
        "merge_content_viewed",
        actor="operator",
        run_id=run_id,
        runner_id=lease.runner_id,
        path=entry["path"],
        index=index,
    )
    session.commit()
    return lease.runner_id


def report_diff(
    session: Session,
    runner_id: str,
    run_id: str,
    lease_id: str,
    entries: list[dict[str, Any]],
    now: int,
) -> Run:
    run = runners.owned_run(session, runner_id, run_id, lease_id, now)
    if session.get(Merge, run_id) is None:
        policy = RunSpec.model_validate(run.spec).merge.policy
        entries = flag_skipped(session, run_id, entries)
        decision = policy_decision(policy, entries)
        session.add(
            Merge(
                run_id=run_id,
                entries=entries,
                decision=decision,
                created_at=now,
                updated_at=now,
            )
        )
        audit.record(
            session,
            "diff_reported",
            actor="runner",
            run_id=run_id,
            runner_id=runner_id,
            entries=len(entries),
            rejected=len(entries) - len(live(entries)),
            sensitive=sum(1 for entry in entries if entry.get("sensitive")),
            policy=policy,
            decided=decision is not None,
        )
        try:
            session.commit()
        except Exception:
            # A repeated report raced this one; the diff of the same disk is the same.
            session.rollback()
            get_merge(session, run_id)
    return runs.transition_run(
        session,
        run_id,
        S.COLLECTING,
        S.WAITING_MERGE,
        lease_id=lease_id,
        actor="runner",
        runner_id=runner_id,
    )


def report_merge(
    session: Session,
    runner_id: str,
    run_id: str,
    lease_id: str,
    report: dict[str, Any] | None,
    conflicts: list[dict[str, Any]] | None,
    now: int,
) -> Run:
    run = runners.owned_run(session, runner_id, run_id, lease_id, now)
    if run.status is S.COMPLETED and report is not None:
        return run
    if run.status is not S.WAITING_MERGE:
        raise InvalidTransitionError(
            f"run {run_id} is {run.status}, expected WAITING_MERGE", code="run_not_waiting_merge"
        )
    merge = get_merge(session, run_id)
    counts = {name: len(paths) for name, paths in (report or {}).items()}
    audit.record(
        session,
        "merge_reported",
        actor="runner",
        run_id=run_id,
        runner_id=runner_id,
        outcome="applied" if report is not None else "conflict",
        conflicts=len(conflicts or []),
        **counts,
    )
    if report is not None:
        merge.report, merge.conflicts, merge.updated_at = report, None, now
        session.add(merge)
        session.commit()
        return runs.transition_run(
            session,
            run_id,
            S.WAITING_MERGE,
            S.COMPLETED,
            lease_id=lease_id,
            actor="runner",
            runner_id=runner_id,
        )
    merge.conflicts, merge.decision, merge.updated_at = conflicts or [], None, now
    session.add(merge)
    session.commit()
    return run


def check_selection(
    entries: Sequence[Mapping[str, Any]], paths: set[str], resolutions: Mapping[str, str]
) -> None:
    changed = live(entries)
    unknown = sorted((paths | set(resolutions)) - {entry["path"] for entry in changed})
    if unknown:
        raise MergeError(
            f"{unknown[0]} is not a mergeable path of the diff", code="merge_path_unknown"
        )
    unselected = sorted(set(resolutions) - paths)
    if unselected:
        raise MergeError(
            f"{unselected[0]} has a resolution but is not selected",
            code="merge_resolution_unselected",
        )
    created_dirs = {
        entry["path"]
        for entry in changed
        if entry["change"] == "created" and entry["kind"] == "dir"
    }
    # Each host path a selection removes, with the entry that has to be selected for it.
    removed = sorted(
        (entry["from"] if entry["change"] == "renamed" else entry["path"], entry["path"])
        for entry in changed
        if entry["change"] in ("deleted", "renamed")
    )
    for entry in changed:
        path = entry["path"]
        if path not in paths:
            continue
        parent = path.rpartition("/")[0]
        if parent in created_dirs and parent not in paths:
            raise MergeError(f"{path} needs {parent} too", code="merge_path_needs_parent")
        if entry["change"] != "deleted" or entry["kind"] != "dir":
            continue
        prefix = f"{path}/"
        at = bisect_left(removed, (prefix, ""))
        while at < len(removed) and removed[at][0].startswith(prefix):
            owner = removed[at][1]
            if owner not in paths:
                raise MergeError(f"{path} needs {owner} too", code="merge_path_needs_parent")
            at += 1


def decide(
    session: Session,
    run_id: str,
    paths: Sequence[str],
    resolutions: Mapping[str, str],
    now: int,
) -> Merge:
    run = runs.get_run(session, run_id)
    if run.status is not S.WAITING_MERGE:
        raise InvalidTransitionError(
            f"run {run_id} is {run.status}, expected WAITING_MERGE", code="run_not_waiting_merge"
        )
    merge = get_merge(session, run_id)
    check_selection(merge.entries, set(paths), resolutions)
    decision = {"paths": sorted(set(paths)), "resolutions": dict(resolutions)}
    decided = session.exec(
        update(Merge)
        .where(col(Merge.run_id) == run_id, col(Merge.decision).is_(None))
        .values(decision=decision, updated_at=now)
    )
    if decided.rowcount == 1:
        audit.record(
            session,
            "merge_decided",
            actor="operator",
            run_id=run_id,
            paths=len(decision["paths"]),
            resolutions=len(decision["resolutions"]),
        )
    session.commit()
    if decided.rowcount != 1:
        raise InvalidTransitionError(
            f"run {run_id} already has a merge decision pending", code="merge_decision_pending"
        )
    session.refresh(merge)
    return merge
