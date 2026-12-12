from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from naos_web import format
from naos_web.events import clock
from naos_web.harness import HARNESSES, harness_name, harness_of
from naos_web.pages import (
    FINISHED,
    LIFECYCLE,
    MERGE_MEANING,
    OPEN_ACTION,
    ROW_ACTIONS,
    RUNNER_TONE,
    STATUS_TONE,
    STOPPABLE,
    RowAction,
    Summary,
    TileValue,
    Tone,
    shown_status,
)

Row = dict[str, Any]
MODEL_REFUSALS = {
    "invalid": "malformed request",
    "denied": "model outside the policy",
    "feature": "provider feature not allowed",
    "budget": "token budget spent",
    "rate": "request rate reached",
    "credential": "credential missing or expired",
    "timeout": "provider timed out",
    "provider": "provider unreachable",
    "aborted": "client left",
}


@dataclass(frozen=True)
class Action:
    label: str
    href: str
    post: bool
    confirm: str
    overlay: bool


@dataclass(frozen=True)
class RunRow:
    id: str
    seq: int
    status: str
    tone: Tone
    workspace: str
    image: str
    secondary: str
    runner: str
    runner_tone: Tone | None
    started: str
    duration: str
    action: Action
    grants: str = ""


@dataclass(frozen=True)
class HeldRow:
    seq: int
    status: str


@dataclass(frozen=True)
class RunnerRow:
    id: str
    name: str
    status: str
    tone: Tone
    slots: str
    lease: str
    percent: int
    heartbeat: str
    held: list[HeldRow]
    load: str
    load_tone: Tone | None
    lease_bar: bool
    seen: str
    rotates: str
    revocable: bool


def _action(run: Row) -> Action:
    action: RowAction = ROW_ACTIONS.get(run["status"], OPEN_ACTION)
    return Action(
        label=action.label,
        href=action.href.format(id=run["id"]),
        post=action.post,
        confirm=action.confirm.format(seq=run["seq"]),
        overlay=action.overlay,
    )


# The merge summary and the failure reason both belong under the spec; a run never has both.
def _secondary(run: Row) -> str:
    if run["status_reason"]:
        return str(run["status_reason"])
    merge = run["merge"]
    if merge is None:
        return ""
    return f"{merge['changed']} files changed, {merge['conflicts']} conflicts"


def run_rows(runs: list[Row], runners: list[Row], now: int) -> list[RunRow]:
    tones = {runner["id"]: RUNNER_TONE[runner["status"]] for runner in runners}
    rows = []
    for run in runs:
        runner = run["runner"]
        image = run["spec"]["image"]
        rows.append(
            RunRow(
                id=run["id"],
                seq=run["seq"],
                status=shown_status(run),
                tone=STATUS_TONE[shown_status(run)],
                workspace=run["workspace"] or format.DASH,
                image=f"{image['id']} \u00b7 {image['digest'].removeprefix('sha256:')[:12]}",
                secondary=_secondary(run),
                runner=runner["name"] if runner else "unassigned",
                runner_tone=tones.get(runner["id"]) if runner else None,
                started=format.ago(run["created_at"], now),
                duration=format.duration(run["started_at"], run["finished_at"], now),
                action=_action(run),
                grants=_waiting(run.get("grants_pending") or 0),
            )
        )
    return rows


def _waiting(count: int) -> str:
    return f"{count} grant{'s' if count > 1 else ''}" if count else ""


# A revoked runner says when it was revoked; a live or lapsed one says where its lease stands.
def _lease(runner: Row, now: int) -> str:
    if runner["status"] == "revoked":
        return f"revoked {format.ago(runner['revoked_at'], now)}"
    return format.lease_left(runner["lease_acquired_at"], runner["lease_expires_at"], now)


@dataclass(frozen=True)
class Fact:
    label: str
    value: str
    mono: bool = False


@dataclass(frozen=True)
class RunnerDetailRow:
    id: str
    name: str
    status: str
    tone: Tone
    meta: list[str]
    load: str
    load_tone: Tone | None
    free: str
    percent: int
    held: list[RunRow]
    placement: list[Fact]
    labels: list[str]
    lease_id: str
    lease_left: str
    lease_percent: int
    facts: list[Fact]
    revocable: bool
    drainable: bool
    runs: list[RunRow]


# Slots read by meaning: none at all is a fault, some free is fine, all taken is busy.
def _load(runner: Row) -> tuple[str, Tone | None]:
    busy, capacity = len(runner["runs"]), runner["capacity"]
    if capacity is None:
        return format.DASH, None
    if capacity == 0:
        return f"{busy}/0", "red"
    return f"{busy}/{capacity}", "blue" if busy >= capacity else "green"


def _lease_id(runner: Row) -> str:
    if runner["status"] == "revoked" or not runner.get("lease_id"):
        return format.DASH
    return str(runner["lease_id"])


def _lease_left(runner: Row, now: int) -> str:
    acquired, expires = runner["lease_acquired_at"], runner["lease_expires_at"]
    if runner["status"] == "live" and acquired is not None and expires is not None:
        return f"{format.left(expires, now)}s of {max(expires - acquired, 0)}s left"
    lapsed = runner.get("lease_lapsed_at")
    if runner["status"] == "stale" and lapsed is not None:
        return f"expired {format.ago(lapsed, now)}"
    return "no live lease"


def _rotates(runner: Row, now: int, span: Callable[[int], str]) -> str:
    if runner["status"] == "revoked":
        return format.DASH
    left = format.left(runner["token_rotates_at"], now)
    return span(left) if left else "next heartbeat"


def _token(runner: Row, now: int) -> str:
    if runner["status"] == "revoked":
        return "refused"
    left = format.left(runner["token_rotates_at"], now)
    return f"rotates in {format.fine(left)}" if left else "rotates on the next heartbeat"


def _previous(runner: Row, now: int) -> str:
    expires = runner.get("prev_token_expires_at")
    if expires is None or runner["status"] == "revoked":
        return format.DASH
    return f"valid {format.fine(format.left(expires, now))} more"


STATE_NOTE = {
    "live": "heartbeat under 30s",
    "stale": "lease expired, fenced",
    "revoked": "token refused",
}


def _runner_state(runner: Row, now: int) -> str:
    status = runner["status"]
    if status == "live" and runner.get("drained_at") is not None:
        return "LIVE \u00b7 draining"
    if status == "live":
        seen = runner["last_heartbeat_at"]
        if seen is not None and now - seen >= 30:
            return f"LIVE \u00b7 heartbeat {format.ago(seen, now)}"
    return f"{status.upper()} \u00b7 {STATE_NOTE[status]}"


def _heartbeat(runner: Row, now: int) -> str:
    seen = format.ago(runner["last_heartbeat_at"], now)
    every = runner.get("heartbeat_seconds")
    return f"{seen} \u00b7 every {every}s" if every and runner["last_heartbeat_at"] else seen


def _agent(placement: Row) -> str | None:
    return f"naos-runner v{placement['version']}" if placement.get("version") else None


def _placement(placement: Row) -> list[Fact]:
    return [
        Fact("Host", placement.get("host") or format.DASH),
        Fact("Address", placement.get("address") or format.DASH, mono=True),
        Fact("Zone", placement.get("zone") or format.DASH),
        Fact("Platform", placement.get("platform") or format.DASH),
        Fact("Agent", _agent(placement) or format.DASH),
    ]


# Runs on the current lease come first, the rest follow newest first.
def _ordered(runner: Row, runs: list[Row]) -> list[Row]:
    held = {run["id"] for run in runner["runs"]}
    return sorted(runs, key=lambda run: (run["id"] not in held, -run["seq"]))


def runner_detail(runner: Row, runs: list[Row], now: int) -> RunnerDetailRow:
    placement: Row = runner.get("placement") or {}
    load, load_tone = _load(runner)
    busy, capacity = len(runner["runs"]), runner["capacity"]
    held = {run["id"] for run in runner["runs"]}
    ordered = run_rows(_ordered(runner, runs), [runner], now)
    meta = [
        f"enrolled {format.ago(runner['created_at'], now)}",
        _agent(placement),
        placement.get("zone"),
        f"{load} slots" if capacity is not None else None,
    ]
    revoked = runner["status"] == "revoked"
    return RunnerDetailRow(
        id=runner["id"],
        name=runner["name"],
        status=runner["status"],
        tone=RUNNER_TONE[runner["status"]],
        meta=[part for part in meta if part],
        load=load,
        load_tone=load_tone,
        free=format.DASH if capacity is None else f"{max(capacity - busy, 0)} free",
        percent=0 if not capacity else round(100 * busy / capacity),
        held=[row for row in ordered if row.id in held],
        placement=_placement(placement),
        labels=list(placement.get("labels") or []),
        lease_id=_lease_id(runner),
        lease_left=_lease_left(runner, now),
        lease_percent=format.lease_percent(
            runner["lease_acquired_at"], runner["lease_expires_at"], now
        ),
        facts=[
            Fact("State", _runner_state(runner, now)),
            Fact("Heartbeat", _heartbeat(runner, now)),
            Fact("Token", _token(runner, now)),
            Fact("Previous token", _previous(runner, now)),
            Fact("Registered", f"{format.ago(runner['created_at'], now)} \u00b7 enrollment token"),
        ],
        revocable=not revoked,
        drainable=not revoked and runner.get("drained_at") is None,
        runs=ordered,
    )


def _fingerprint(fingerprint: str | None) -> str:
    return f"sha256 {fingerprint[:6]}\u2026{fingerprint[-6:]}" if fingerprint else format.DASH


# Whether naos-cli may attach past the API, and what it then dials and pins.
def direct_console(row: Row) -> list[Fact]:
    if not row.get("enabled"):
        state = "off"
    elif row.get("fingerprint"):
        state = "on \u00b7 listening"
    else:
        state = "on \u00b7 waiting for the runner"
    address = f"{row['address']}:{row['port']}" if row.get("address") else format.DASH
    return [
        Fact("State", state),
        Fact("Address", address, mono=True),
        Fact("Fingerprint", _fingerprint(row.get("fingerprint")), mono=True),
    ]


def runner_rows(runners: list[Row], now: int) -> list[RunnerRow]:
    rows = []
    for runner in runners:
        load, load_tone = _load(runner)
        revoked = runner["status"] == "revoked"
        rows.append(
            RunnerRow(
                id=runner["id"],
                name=runner["name"],
                status=runner["status"],
                tone=RUNNER_TONE[runner["status"]],
                slots=format.slots(runner["capacity"], len(runner["runs"])),
                lease=_lease(runner, now),
                percent=format.lease_percent(
                    runner["lease_acquired_at"], runner["lease_expires_at"], now
                ),
                heartbeat=format.heartbeat_ago(runner["last_heartbeat_at"], now),
                held=[HeldRow(seq=held["seq"], status=held["status"]) for held in runner["runs"]],
                load=load,
                load_tone=load_tone,
                lease_bar=not revoked,
                seen=format.DASH if revoked else format.ago(runner["last_heartbeat_at"], now),
                rotates=_rotates(runner, now, format.coarse),
                revocable=not revoked,
            )
        )
    return rows


def pick(runners: list[Row], state: str, query: str) -> list[Row]:
    needle = query.strip().lower()
    return [
        runner
        for runner in runners
        if (state == "all" or runner["status"] == state)
        and (not needle or needle in runner["name"].lower() or needle in runner["id"].lower())
    ]


def fleet(runners: list[Row]) -> Summary:
    counts = {status: 0 for status in STATE_NOTE}
    for runner in runners:
        counts[runner["status"]] += 1
    live = [runner for runner in runners if runner["status"] == "live"]
    slots = sum(runner["capacity"] or 0 for runner in live)
    busy = sum(len(runner["runs"]) for runner in live)
    return Summary(
        subtitle=(
            f"{len(runners)} enrolled \u00b7 {counts['live']} live \u00b7 "
            f"{busy} of {slots} slots busy"
        ),
        values={
            **{
                status: TileValue(str(count), STATE_NOTE[status])
                for status, count in counts.items()
            },
            "slots_busy": TileValue(f"{busy} / {slots}", "across live runners"),
        },
    )


@dataclass(frozen=True)
class Step:
    name: str
    mark: str
    at: str


@dataclass(frozen=True)
class RunRunnerRow:
    id: str
    name: str
    tone: Tone
    slots: str
    percent: int
    lease: str
    facts: list[Fact]


@dataclass(frozen=True)
class Meter:
    label: str
    value: str
    percent: int
    tone: Tone


@dataclass(frozen=True)
class RunProvider:
    name: str
    api: str
    models: str
    credential: str


@dataclass(frozen=True)
class RunRefusal:
    id: str
    time: str
    target: str
    reason: str
    category: str
    tone: Tone


@dataclass(frozen=True)
class RunModelRow:
    policy_id: str
    policy_name: str
    calls: str
    meters: list[Meter]
    providers: list[RunProvider]
    refusals: list[RunRefusal]


@dataclass(frozen=True)
class RunDetailRow:
    id: str
    seq: int
    status: str
    tone: Tone
    workspace: str
    image: str
    runner: str
    runner_tone: Tone | None
    started: str
    elapsed: str
    attempt: str
    stoppable: bool
    suspendable: bool
    resumable: bool
    deletable: bool
    profile_id: str | None
    run: list[Fact]
    policy: list[Fact]
    holder: RunRunnerRow | None
    steps: list[Step]
    model: RunModelRow | None


def _size(mib: int) -> str:
    return f"{mib // 1024} GiB" if mib % 1024 == 0 else f"{mib} MiB"


def _image(ref: Row, images: list[Row]) -> str:
    found = next(
        (row for row in images if row["id"] == ref["id"] and row["digest"] == ref["digest"]), None
    )
    tail = f"v{found['version']}" if found else ref["digest"].removeprefix("sha256:")[:12]
    return f"{ref['id']} \u00b7 {tail}"


def _state(run: Row) -> str:
    if run.get("suspended_at"):
        return f"SUSPENDED \u00b7 paused by {run['suspended_by']}"
    if run["status_reason"]:
        return f"{run['status']} \u00b7 {run['status_reason']}"
    if run["runner"]:
        return f"{run['status']} \u00b7 claimed by {run['runner']['name']}"
    return str(run["status"])


def _egress(policy: Row | None) -> str:
    if policy is None:
        return "no policy"
    hosts = len(policy["document"].get("allow", []))
    return f"allowlist \u00b7 {hosts} host{'s' if hosts != 1 else ''}"


# Only the credential names are counted; a value never reaches the web.
def _secrets(run: Row) -> str:
    servers = (run.get("mcp_document") or {}).get("servers", [])
    bound = len({server["credential"] for server in servers} - {None})
    return f"{bound} bound \u00b7 never logged" if bound else "none bound"


def model_line(document: Row) -> str:
    providers = document["providers"]
    models = sum(len(provider["models"]) for provider in providers)
    return (
        f"{len(providers)} provider{'s' if len(providers) != 1 else ''} \u00b7 "
        f"{models} model{'s' if models != 1 else ''}"
    )


def _meter(label: str, spent: int, budget: int) -> Meter:
    percent = spent * 100 // budget
    tone: Tone = "red" if percent >= 100 else "amber" if percent >= 90 else "green"
    value = f"{format.grouped(spent)} of {format.grouped(budget)} \u00b7 {percent}%"
    return Meter(label, value, min(percent, 100), tone)


# A refusal is told by its category; the gateway never logs a prompt or a reason in words.
def _refusal(row: Row) -> RunRefusal:
    category = row["category"]
    return RunRefusal(
        id=row["id"],
        time=clock(row["at"]),
        target=f"{row['provider']} / {row['model']}",
        reason=MODEL_REFUSALS.get(category, "refused"),
        category=category,
        tone="amber" if category in ("budget", "rate") else "red",
    )


def _model(policy: Row | None, usage: Row | None) -> RunModelRow | None:
    if policy is None or usage is None:
        return None
    document, denied = policy["document"], usage["denied"]
    return RunModelRow(
        policy_id=policy["id"],
        policy_name=str(policy.get("name") or policy["id"]),
        calls=f"{usage['calls']} \u00b7 {denied} refused" if denied else str(usage["calls"]),
        meters=[
            _meter("Input tokens", usage["input_tokens"], document["max_input_tokens"]),
            _meter("Output tokens", usage["output_tokens"], document["max_output_tokens"]),
        ],
        providers=[
            RunProvider(
                name=provider["name"],
                api=provider["api"],
                models=" \u00b7 ".join(provider["models"]),
                credential=provider["credential"],
            )
            for provider in document["providers"]
        ],
        refusals=[_refusal(row) for row in usage["refusals"]],
    )


def _fencing(run: Row, runner: Row | None) -> str:
    if not run.get("lease_id"):
        return "off \u00b7 no lease held"
    if runner is None or runner["lease_acquired_at"] is None or runner["lease_expires_at"] is None:
        return "on"
    return f"on \u00b7 {runner['lease_expires_at'] - runner['lease_acquired_at']}s ttl"


def _reached(events: list[Row]) -> dict[str, int]:
    reached: dict[str, int] = {}
    for event in events:
        if event["event"] == "run_created":
            reached["PENDING"] = event["at"]
        elif event["event"] == "run_transition":
            reached[str(event["data"]["to"])] = event["at"]
    return reached


# FAILED and CANCELLED leave the path, so the timeline ends on them after the last step reached.
def _steps(run: Row, events: list[Row], now: int) -> list[Step]:
    reached = _reached(events)
    status = run["status"]
    current = LIFECYCLE.index(status) if status in LIFECYCLE else -1
    steps = []
    for index, name in enumerate(LIFECYCLE):
        if name == status:
            steps.append(Step(name, "current", "current"))
        elif name in reached and (current < 0 or index < current):
            steps.append(Step(name, "done", format.ago(reached[name], now)))
        else:
            steps.append(Step(name, "future", format.DASH))
    if current < 0:
        last = max((i for i, s in enumerate(steps) if s.mark == "done"), default=-1)
        steps = [*steps[: last + 1], Step(status, "exit", format.ago(run["finished_at"], now))]
    return steps


def _holder(runner: Row, now: int) -> RunRunnerRow:
    return RunRunnerRow(
        id=runner["id"],
        name=runner["name"],
        tone=RUNNER_TONE[runner["status"]],
        slots=format.slots(runner["capacity"], len(runner["runs"])),
        percent=format.lease_percent(runner["lease_acquired_at"], runner["lease_expires_at"], now),
        lease=f"{_lease(runner, now)} \u00b7 renewed on every heartbeat",
        facts=[
            Fact("Host", (runner.get("placement") or {}).get("host") or format.DASH),
            Fact("Address", (runner.get("placement") or {}).get("address") or format.DASH),
            Fact("Heartbeat", format.ago(runner["last_heartbeat_at"], now)),
            Fact("Token", _token(runner, now)),
        ],
    )


def run_detail(
    run: Row,
    events: list[Row],
    runner: Row | None,
    policies: dict[str, Row],
    images: list[Row],
    profile: Row | None,
    usage: Row | None,
    now: int,
) -> RunDetailRow:
    spec = run["spec"]
    runtime = spec["runtime"]
    started = format.ago(run["started_at"], now)
    elapsed = format.duration(run["started_at"], run["finished_at"], now)
    merge = spec["merge"]["policy"]
    model = policies.get("model")
    size = f"{runtime['cpu']} vCPU \u00b7 {_size(runtime['memory_mib'])}"
    return RunDetailRow(
        id=run["id"],
        seq=run["seq"],
        status=shown_status(run),
        tone=STATUS_TONE[shown_status(run)],
        workspace=run["workspace"] or format.DASH,
        image=spec["image"]["id"],
        runner=run["runner"]["name"] if run["runner"] else "unassigned",
        runner_tone=RUNNER_TONE[runner["status"]] if runner and run["runner"] else None,
        started=f"started {started}" if run["started_at"] else "not started",
        elapsed=elapsed,
        attempt=f"attempt {format.DASH}",
        stoppable=run["status"] in STOPPABLE,
        suspendable=shown_status(run) == "STARTED",
        resumable=shown_status(run) == "SUSPENDED",
        deletable=run["status"] in FINISHED,
        profile_id=profile["id"] if profile else None,
        run=[
            Fact("Run id", run["id"], mono=True),
            Fact("State", _state(run)),
            Fact("Spec", f"{run['workspace'] or format.DASH} \u00b7 {spec['image']['id']}"),
            Fact("Image", _image(spec["image"], images), mono=True),
            Fact("Profile", f"{profile['name']} \u00b7 {size}" if profile else size),
            Fact("Agent", harness_name(harness_of(spec))),
            Fact(
                "Started",
                f"{started} \u00b7 {elapsed} elapsed" if run["started_at"] else format.DASH,
            ),
            Fact("Attempt", format.DASH),
        ],
        policy=[
            Fact("Merge policy", f"{merge} \u00b7 {MERGE_MEANING[merge]}"),
            Fact("Approvals", format.DASH),
            Fact("Timeouts", f"run {format.coarse(spec['timeout'])} \u00b7 idle {format.DASH}"),
            Fact("Network egress", _egress(policies.get("network"))),
            Fact("Secrets", _secrets(run)),
            Fact("Model", model_line(model["document"]) if model else "no policy"),
            Fact("Artifacts", format.DASH),
            Fact("Lease fencing", _fencing(run, runner)),
        ],
        holder=_holder(runner, now) if runner else None,
        steps=_steps(run, events, now),
        model=_model(model, usage),
    )


@dataclass(frozen=True)
class ImageRow:
    id: str
    name: str
    named: bool
    version: str
    built: str
    digest: str
    host: str
    path: str
    registered: str
    size: str
    in_use: bool
    tone: Tone
    runs: str
    tags: str


@dataclass(frozen=True)
class ImageDetailRow:
    id: str
    name: str
    named: bool
    in_use: bool
    tone: Tone
    meta: list[str]
    digest_head: str
    digest_tail: str
    url: str
    facts: list[Fact]
    booting: list[RunRow]
    runs: list[RunRow]
    finished: int
    agents: list["ImageAgentRow"]
    agents_note: str


@dataclass(frozen=True)
class ImageAgentRow:
    name: str
    title: str
    state: str
    tone: Tone
    apis: str
    access: str
    access_note: str
    profiles: str
    runs: str
    present: bool


GIB = 1 << 30
AGENT_TAG = "agent"
STATED = " \u00b7 stated at registration"
UNSTATED = "not stated"


def _gib(size: int) -> str:
    return f"{size / GIB:.1f}"


def _short_digest(digest: str) -> str:
    hexes = digest.removeprefix("sha256:")
    return f"sha256:{hexes[:8]}\u2026{hexes[-4:]}"


def _usage(image: Row) -> str:
    opened, total = image["runs_open"], image["runs_total"]
    if opened:
        return f"{opened} run{'s' if opened != 1 else ''}"
    return "no runs" if not total else f"{total} finished"


def image_rows(images: list[Row], now: int) -> list[ImageRow]:
    rows = []
    for image in images:
        source = urlsplit(image["url"])
        in_use = image["runs_open"] > 0
        rows.append(
            ImageRow(
                id=image["id"],
                name=image["name"] or image["id"],
                named=bool(image["name"]),
                version=image["version"],
                built=(
                    f"built {format.ago(image['built_at'], now)}"
                    if image["built_at"] is not None
                    else "build date not stated"
                ),
                digest=_short_digest(image["digest"]),
                host=source.netloc,
                path=source.path,
                registered=format.ago(image["created_at"], now),
                size=(
                    f"{_gib(image['size_bytes'])} GiB"
                    if image["size_bytes"] is not None
                    else "size not stated"
                ),
                in_use=in_use,
                tone="green" if in_use else "faint",
                runs=_usage(image),
                tags=tags_text(image),
            )
        )
    return rows


def image_tags(image: Row) -> list[str]:
    tags: list[str] = image.get("tags") or [AGENT_TAG]
    return tags


def tags_text(image: Row) -> str:
    return " \u00b7 ".join(image_tags(image))


def pick_images(images: list[Row], state: str, query: str) -> list[Row]:
    needle = query.strip().lower().removeprefix("sha256:")
    return [
        image
        for image in images
        if (state == "all" or (image["runs_open"] > 0) == (state == "in_use"))
        and (
            not needle
            or any(
                needle in str(image[key] or "").lower()
                for key in ("id", "name", "version", "digest")
            )
        )
    ]


def catalog(images: list[Row]) -> Summary:
    in_use = [image for image in images if image["runs_open"] > 0]
    sized = [image["size_bytes"] for image in images if image["size_bytes"] is not None]
    booting = sum(image["runs_open"] for image in in_use)
    total = _gib(sum(sized)) if sized else format.DASH
    stated = (
        f"GiB across {len(images)} images"
        if len(sized) == len(images)
        else f"GiB \u00b7 size stated for {len(sized)} of {len(images)}"
    )
    return Summary(
        subtitle=(
            f"{len(images)} registered \u00b7 {len(in_use)} in use"
            + (f" \u00b7 {total} GiB stated" if sized else "")
        ),
        values={
            "registered": TileValue(str(len(images)), "in the catalog"),
            "in_use": TileValue(str(len(in_use)), f"booting {booting} runs"),
            "unused": TileValue(str(len(images) - len(in_use)), "no run boots them"),
            "catalog_size": TileValue(total, stated if sized else "no size stated"),
        },
    )


def image_busy_note(image: Row, runs: list[Row]) -> str:
    named = " and ".join(
        f"#{run['seq']} {run['status']}" for run in runs if run["status"] not in FINISHED
    )
    used = named or "an active run"
    return f"image {image['id']} is used by {used}. Delete it once they end."


# Runs still booting the image come first, the rest follow newest first.
def _counted(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}" if count else "\u2014"


# Every agent naos knows, as the image's manifest states it; without one nothing is known.
def image_agents(image: Row, runs: list[Row], profiles: list[Row]) -> list[ImageAgentRow]:
    stated = {agent["name"]: agent for agent in image.get("agents") or []}
    rows = []
    for name in sorted(HARNESSES):
        agent = stated.get(name)
        used = sum(harness_of(profile["spec"]) == name for profile in profiles)
        booted = sum(harness_of(run["spec"]) == name for run in runs)
        tone: Tone = "grey"
        if image.get("agents") is None:
            state, note = "NOT STATED", "the image states no agents"
        elif agent is None:
            state, note = "NOT IN IMAGE", "a Run naming it is refused"
        else:
            state, tone, note = "IN IMAGE", "green", ""
        apis = agent["apis"] if agent else []
        if agent and agent["subscription"]:
            access, note = "api key or subscription", "subscription: claude setup-token"
        elif agent:
            access = "api key"
            note = "skips models of other apis" if len(apis) < 3 else ""
        else:
            access = "\u2014"
        rows.append(
            ImageAgentRow(
                name=name,
                title=agent["title"] if agent else harness_name(name),
                state=state,
                tone=tone,
                apis=" \u00b7 ".join(apis) or "\u2014",
                access=access,
                access_note=note,
                profiles=_counted(used, "profile"),
                runs=_counted(booted, "run"),
                present=agent is not None,
            )
        )
    return rows


def _agents_fact(image: Row) -> str:
    stated = image.get("agents")
    if stated is None:
        return "not stated \u00b7 registered without a manifest"
    return f"{len(stated)} of {len(HARNESSES)} \u00b7 from the build manifest"


def image_detail(
    image: Row, runs: list[Row], now: int, profiles: list[Row] | None = None
) -> ImageDetailRow:
    ordered = run_rows(
        sorted(runs, key=lambda run: (run["status"] in FINISHED, -run["seq"])), [], now
    )
    booting = [row for row in ordered if row.status not in FINISHED]
    opened = image["runs_open"]
    size = image["size_bytes"]
    built = image["built_at"]
    hexes = image["digest"].removeprefix("sha256:")
    registered = format.ago(image["created_at"], now)
    meta = [
        f"registered {registered}",
        image["version"],
        f"{_gib(size)} GiB" if size is not None else None,
        f"{opened} run{'s' if opened != 1 else ''} booting" if opened else None,
    ]
    return ImageDetailRow(
        id=image["id"],
        name=image["name"] or image["id"],
        named=bool(image["name"]),
        in_use=opened > 0,
        tone="green" if opened else "faint",
        meta=[part for part in meta if part],
        digest_head=f"sha256:{hexes[:32]}",
        digest_tail=hexes[32:],
        url=image["url"],
        facts=[
            Fact("Version", image["version"]),
            Fact("Size", UNSTATED if size is None else f"{_gib(size)} GiB{STATED}"),
            Fact("Built", UNSTATED if built is None else f"{format.ago(built, now)}{STATED}"),
            Fact("Registered", f"{registered} \u00b7 by operator"),
            Fact("Booting", f"{opened} run{'s' if opened != 1 else ''}" if opened else "none"),
            Fact("Tags", f"{tags_text(image)}{STATED if image.get('tags') else ''}"),
            Fact("Agents", _agents_fact(image)),
        ],
        booting=booting,
        runs=ordered,
        finished=len(ordered) - len(booting),
        agents=image_agents(image, runs, profiles or []),
        agents_note=(
            "from the build manifest \u00b7 its sha256 matches the digest"
            if image.get("agents") is not None
            else "registered without a manifest \u00b7 Runs on it are not checked"
        ),
    )
