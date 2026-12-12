from dataclasses import dataclass

from naos_web import format
from naos_web.changes import Banner
from naos_web.client import Row
from naos_web.pages import Tone

OPEN = ("requested", "collecting", "waiting")
CLOSED_TONE: dict[str, Tone] = {
    "applied": "green",
    "failed": "red",
    "rejected": "grey",
    "cancelled": "grey",
    "requested": "blue",
    "collecting": "blue",
    "waiting": "amber",
}
HISTORY_NOTE = (
    "Each checkpoint freezes the agent's disk for a moment. The final merge happens when the run "
    "ends."
)


@dataclass(frozen=True)
class MergeNow:
    reason: str | None

    @property
    def ready(self) -> bool:
        return self.reason is None


@dataclass(frozen=True)
class Past:
    seq: int
    status: str
    tone: Tone
    text: str
    ago: str
    href: str
    current: bool


@dataclass(frozen=True)
class Closed:
    seq: int
    status: str
    label: str
    banner: Banner
    polling: bool


def _writable(policies: dict[str, Row]) -> bool:
    document = (policies.get("mount") or {}).get("document") or {}
    workdir = document.get("workdir")
    return any(
        mount["guest_path"] == workdir and mount["mode"] == "rw"
        for mount in document.get("mounts", [])
    )


def _can_freeze(run: Row, images: list[Row]) -> bool:
    image = run["spec"]["image"]["id"]
    return any(row["id"] == image and row.get("checkpoint") for row in images)


def open_of(checkpoints: list[Row]) -> Row | None:
    return next((row for row in checkpoints if row["status"] in OPEN), None)


# The same refusals the api answers 409 with, named before the operator asks.
def merge_now(
    run: Row, policies: dict[str, Row], images: list[Row], checkpoints: list[Row]
) -> MergeNow | None:
    if run["status"] != "STARTED":
        return None
    if run.get("suspended_at"):
        return MergeNow("The run is suspended: resume it first.")
    opened = open_of(checkpoints)
    if not _writable(policies):
        return MergeNow("The run has no writable workspace: nothing it writes reaches the host.")
    if run["spec"]["merge"]["policy"] == "never":
        return MergeNow("The run's merge policy is never: its changes never reach the host.")
    if not _can_freeze(run, images):
        return MergeNow(
            "The image of this run cannot freeze its disk: its changes merge when the run ends."
        )
    if opened is not None:
        return MergeNow(f"Checkpoint {opened['seq']} is still open: decide it first.")
    return MergeNow(None)


def shown(checkpoints: list[Row], seq: int | None) -> Row | None:
    if seq is not None:
        return next((row for row in checkpoints if row["seq"] == seq), None)
    return open_of(checkpoints) or (checkpoints[-1] if checkpoints else None)


def _counts(report: Row) -> str:
    return (
        f"{len(report['applied'])} applied · {len(report['skipped'])} skipped · "
        f"{len(report['exported'])} exported · {len(report['backed_up'])} backed up"
    )


def _going(run: Row) -> str:
    return " The run keeps going." if run["status"] == "STARTED" else ""


def banner(point: Row, run: Row, workspace: str, runner: str, now: int) -> Banner:
    seq, status = point["seq"], point["status"]
    policy = run["spec"]["merge"]["policy"]
    going = _going(run)
    if status == "requested":
        return Banner(
            "blue",
            f"Checkpoint {seq} · requested",
            f"Waiting for runner {runner} to freeze the agent's disk.{going}",
        )
    if status == "collecting":
        return Banner(
            "blue",
            f"Checkpoint {seq} · collecting",
            f"The agent's disk was frozen and copied; runner {runner} is reading the changes "
            f"from the copy.{going}",
        )
    if status == "applied":
        report = point["report"] or {}
        if not point["entries"] or not any(report.values()):
            return Banner(
                "green",
                f"Checkpoint {seq} · nothing to merge",
                f"The agent changed nothing that is not on the host already.{going}",
            )
        return Banner(
            "green",
            f"Checkpoint {seq} applied · {_counts(report)}",
            f"The changes are in {workspace}.{going} What was left out comes back flagged as "
            "left out before in the next checkpoint and in the final merge.",
        )
    if status == "failed":
        return Banner(
            "red",
            f"Checkpoint {seq} failed · {point['reason'] or 'no reason given'}",
            f"Nothing reached {workspace}.{going} Merge now asks for a new checkpoint; the "
            "audit keeps the reason.",
        )
    if status == "rejected":
        return Banner(
            "grey",
            f"Checkpoint {seq} rejected",
            f"Nothing reached {workspace}.{going} Its changes come back flagged as left out "
            "before in the next checkpoint and in the final merge.",
        )
    if status == "cancelled":
        return Banner(
            "grey",
            f"Checkpoint {seq} cancelled",
            "The run stopped before the checkpoint was decided; its changes are in the final "
            "merge.",
        )
    if point["conflicts"]:
        count = len(point["conflicts"])
        return Banner(
            "red",
            f"Checkpoint {seq} · {count} conflict{'' if count == 1 else 's'} · nothing was written",
            "The runner compared every selected path with the host before writing and stopped: "
            f"the host changed since the checkpoint. Resolve each conflict and send the decision "
            f"again.{going}",
        )
    if point["decision"] is not None:
        paths = len(point["decision"]["paths"])
        return Banner(
            "blue",
            f"Checkpoint {seq} · decision sent · runner {runner} is applying it",
            f"You selected {paths} path{'' if paths == 1 else 's'} "
            f"{format.ago(point['updated_at'], now)}. The selection is locked until the runner "
            f"reports: the merge applies, or conflicts come back here with nothing written.{going}",
        )
    return Banner(
        "amber",
        f"Checkpoint {seq} · waiting for your decision · merge policy {policy}",
        f"The run keeps going while you decide. What you merge lands in {workspace} and drops "
        "out of the next diff; what you leave out comes back flagged as left out before.",
    )


def closed(point: Row, banner_row: Banner) -> Closed:
    return Closed(
        seq=point["seq"],
        status=point["status"],
        label=f"Changes · checkpoint {point['seq']}",
        banner=banner_row,
        polling=point["status"] in ("requested", "collecting"),
    )


def _past(row: Row) -> str:
    status = row["status"]
    if status == "failed":
        return row["reason"] or "no reason given"
    if row["changed"] is None:
        return "collecting" if status in OPEN else "no changes read"
    parts = [f"{row['changed']} changed"]
    if row["conflicts"]:
        parts.append(f"{row['conflicts']} conflicts")
    if status == "waiting":
        parts.append("decision sent" if row["decided"] else "waiting for a decision")
    return " · ".join(parts)


def history(run_id: str, checkpoints: list[Row], current: int | None, now: int) -> list[Past]:
    return [
        Past(
            seq=row["seq"],
            status=row["status"],
            tone=CLOSED_TONE.get(row["status"], "grey"),
            text=_past(row),
            ago=format.ago(row["updated_at"], now),
            href=f"/runs/{run_id}/checkpoints/{row['seq']}",
            current=row["seq"] == current,
        )
        for row in reversed(checkpoints)
    ]
