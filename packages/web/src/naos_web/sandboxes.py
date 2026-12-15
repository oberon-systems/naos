from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import quote

from naos_web import format
from naos_web.client import Row
from naos_web.new_run import FormError, Option, policy_label, policy_name, short
from naos_web.pages import Summary, TileValue, Tone
from naos_web.rows import Fact, image_tags

Mode = Literal["new", "edit"]
Used = Literal["all", "used", "unused"]
BranchState = Literal["all", "ready", "building", "failed"]
SANDBOX_TAG = "sandbox"
GIB = 1024**3
STATUS: dict[str, Tone] = {"ready": "green", "building": "blue", "failed": "red"}
NEW: dict[str, str] = {
    "image": "",
    "recipe": "",
    "cpu": "2",
    "memory_mib": "2048",
    "disk_gib": "10",
    "build": "",
    "run": "",
    "job_timeout_seconds": "3600",
    "max_jobs": "4",
    "output_bytes": "262144",
}
NUMBERS = {
    "cpu": "CPU",
    "memory_mib": "Memory",
    "disk_gib": "Disk",
    "job_timeout_seconds": "Job timeout",
    "max_jobs": "Max jobs",
    "output_bytes": "Output",
}
CLOSED = "none \u2014 no egress"


def _plural(count: int, word: str, words: str = "") -> str:
    return f"{count} {word}" if count == 1 else f"{count} {words or word + 's'}"


def _size(size: int | None) -> str:
    if size is None:
        return format.DASH
    return f"{size / GIB:.1f} GiB" if size >= GIB // 10 else f"{size // (1024 * 1024)} MiB"


def _digest(digest: str | None) -> str:
    if not digest:
        return "no recipe"
    bare = digest.removeprefix("sha256:")
    return f"sha256:{bare[:4]}\u2026{bare[-4:]}"


def _lines(script: str | None) -> str:
    if not script:
        return "the base image as is"
    return f"{_plural(len(script.splitlines()), 'line')} · runs as root"


def _image(images: dict[str, Row], ref: Row) -> str:
    image = images.get(ref["id"])
    return f"{ref['id']} · v{image['version']}" if image else ref["id"]


def _network(policies: dict[str, Row], ref: Row) -> str:
    policy = policies.get(ref["policy"] or "")
    if policy is not None:
        return policy_name(policy)
    return ref["policy"] or "none"


def _branches_of(profile: Row, branches: list[Row]) -> list[Row]:
    return [branch for branch in branches if branch["profile_id"] == profile["id"]]


def shelf(profiles: list[Row], branches: list[Row]) -> Summary:
    ready = [branch for branch in branches if branch["status"] == "ready"]
    failed = sum(branch["status"] == "failed" for branch in branches)
    runners = len({branch["runner_id"] for branch in ready})
    cache = sum(branch["size_bytes"] or 0 for branch in branches)
    holding = len({branch["runner_id"] for branch in branches})
    return Summary(
        subtitle=(
            f"{_plural(len(profiles), 'sandbox profile')} · "
            f"{_plural(len(branches), 'branch', 'branches')} on {_plural(holding, 'runner')}"
        ),
        values={
            "profiles": TileValue(str(len(profiles)), "base image, recipe, limits"),
            "ready": TileValue(str(len(ready)), f"cached on {_plural(runners, 'runner')}"),
            "failed": TileValue(str(failed), "recipe exited non-zero"),
            "cache": TileValue(_size(cache) if cache else "0", "on runner disks"),
        },
    )


@dataclass(frozen=True)
class SandboxRow:
    id: str
    short_id: str
    name: str
    tone: Tone
    image: str
    image_note: str
    recipe: str
    recipe_note: str
    build: str
    run: str
    runtime: str
    disk: str
    branches: str
    branches_note: str


def _branch_count(held: list[Row], now: int) -> tuple[str, str]:
    if not held:
        return "no branch", "built when a Run needs it"
    counts: dict[str, int] = {}
    for branch in held:
        counts[branch["status"]] = counts.get(branch["status"], 0) + 1
    used = [branch["used_at"] for branch in held if branch["used_at"] is not None]
    note = f"used {format.ago(max(used), now)}" if used else "not used yet"
    return ", ".join(f"{count} {status}" for status, count in counts.items()), note


def sandbox_rows(
    profiles: list[Row], branches: list[Row], images: list[Row], policies: list[Row], now: int
) -> list[SandboxRow]:
    by_image = {image["id"]: image for image in images}
    by_policy = {policy["id"]: policy for policy in policies}
    rows = []
    for profile in profiles:
        spec, runtime = profile["spec"], profile["spec"]["runtime"]
        held = _branches_of(profile, branches)
        count, note = _branch_count(held, now)
        rows.append(
            SandboxRow(
                id=profile["id"],
                short_id=short(profile["id"]),
                name=profile["name"],
                tone="green" if any(b["status"] == "ready" for b in held) else "faint",
                image=_image(by_image, spec["image"]),
                image_note=_digest(spec["image"]["digest"]),
                recipe=_digest(spec.get("recipe")),
                recipe_note=_lines(profile.get("recipe")),
                build=f"build · {_network(by_policy, spec['network']['build'])}",
                run=f"run · {_network(by_policy, spec['network']['run'])}",
                runtime=f"{runtime['cpu']} cpu · {runtime['memory_mib']} MiB",
                disk=f"{runtime['disk_gib']} GiB disk",
                branches=count,
                branches_note=note,
            )
        )
    return rows


def pick_profiles(profiles: list[Row], branches: list[Row], state: str, query: str) -> list[Row]:
    needle = query.strip().lower()
    holding = {branch["profile_id"] for branch in branches}
    return [
        profile
        for profile in profiles
        if (state == "all" or (profile["id"] in holding) == (state == "used"))
        and (
            not needle
            or needle in profile["name"].lower()
            or needle in profile["id"].lower()
            or needle in profile["spec"]["image"]["id"].lower()
        )
    ]


@dataclass(frozen=True)
class BranchRow:
    runner_id: str
    key: str
    short_key: str
    profile: str
    tone: Tone
    runner: str
    runner_note: str
    image: str
    recipe: str
    status: str
    status_tone: Tone
    status_note: str
    size: str
    built: str
    used: str


def _status_note(branch: Row) -> str:
    if branch["status"] == "building":
        return "recipe running"
    if branch["exit_code"] is None:
        return "no exit code"
    return f"exit {branch['exit_code']}"


def _built(branch: Row, now: int) -> str:
    if branch["status"] == "building":
        return f"started {format.ago(branch['created_at'], now)}"
    stamp = branch["built_at"] or branch["updated_at"]
    word = "failed" if branch["status"] == "failed" else "built"
    return f"{word} {format.ago(stamp, now)}"


def branch_rows(branches: list[Row], runners: dict[str, str], now: int) -> list[BranchRow]:
    rows = []
    for branch in branches:
        status, runner_id = branch["status"], str(branch["runner_id"])
        rows.append(
            BranchRow(
                runner_id=branch["runner_id"],
                key=branch["key"],
                short_key=f"{branch['key'][:12]}\u2026",
                profile=branch["profile_name"],
                tone="green" if status == "ready" else "faint",
                runner=runners.get(runner_id, runner_id),
                runner_note=short(branch["runner_id"]),
                image=branch["image_id"],
                recipe=(
                    f"recipe {_digest(branch['recipe_digest'])}"
                    if branch["recipe_digest"]
                    else "no recipe"
                ),
                status=status.upper(),
                status_tone=STATUS.get(status, "grey"),
                status_note=_status_note(branch),
                size=_size(branch["size_bytes"]),
                built=_built(branch, now),
                used=f"used {format.ago(branch['used_at'], now)}"
                if branch["used_at"] is not None
                else "never used",
            )
        )
    return rows


def pick_branches(branches: list[Row], state: str, query: str) -> list[Row]:
    needle = query.strip().lower()
    return [
        branch
        for branch in branches
        if (state == "all" or branch["status"] == state)
        and (
            not needle
            or needle in branch["profile_name"].lower()
            or needle in branch["runner_id"].lower()
            or needle in branch["key"]
        )
    ]


def find_branch(branches: list[Row], runner_id: str, key: str) -> Row | None:
    return next(
        (b for b in branches if b["runner_id"] == runner_id and b["key"] == key),
        None,
    )


@dataclass(frozen=True)
class Named:
    id: str
    name: str
    skills: str


@dataclass(frozen=True)
class SandboxDetail:
    id: str
    name: str
    tone: Tone
    pill: str
    pill_tone: Tone
    meta: list[str]
    facts: list[Fact]
    recipe: str
    recipe_digest: str
    named: list[Named]
    branches: list[BranchRow]


def _pill(held: list[Row]) -> tuple[str, Tone]:
    statuses = {branch["status"] for branch in held}
    for status in ("ready", "building", "failed"):
        if status in statuses:
            return status.upper(), STATUS[status]
    return "NO BRANCH", "grey"


def _skills(policy: Row, name: str) -> str:
    peers = [peer for peer in policy["document"]["peers"] if peer.get("sandbox") == name]
    skills = {skill for peer in peers for skill in peer["skills"]}
    return _plural(len(skills), "skill")


def sandbox_detail(
    profile: Row,
    branches: list[Row],
    images: list[Row],
    policies: list[Row],
    runners: dict[str, str],
    now: int,
) -> SandboxDetail:
    spec, runtime, limits = profile["spec"], profile["spec"]["runtime"], profile["spec"]["limits"]
    by_image = {image["id"]: image for image in images}
    by_policy = {policy["id"]: policy for policy in policies}
    held = _branches_of(profile, branches)
    named = [by_policy[policy_id] for policy_id in profile["policies"] if policy_id in by_policy]
    changed = profile["updated_at"] != profile["created_at"]
    pill, pill_tone = _pill(held)
    meta = [
        f"{'updated' if changed else 'created'} {format.ago(profile['updated_at'], now)}",
        f"{runtime['cpu']} cpu · {runtime['memory_mib']} MiB · {runtime['disk_gib']} GiB",
        _plural(len(held), "branch", "branches"),
    ]
    if named:
        meta.append(f"named by {', '.join(policy_name(policy) for policy in named)}")
    return SandboxDetail(
        id=profile["id"],
        name=profile["name"],
        tone="green" if pill == "READY" else "faint",
        pill=pill,
        pill_tone=pill_tone,
        meta=meta,
        facts=[
            Fact("Image", _image(by_image, spec["image"])),
            Fact("Digest", _digest(spec["image"]["digest"]), mono=True),
            Fact("CPU", f"{runtime['cpu']} cpu"),
            Fact("Memory", f"{runtime['memory_mib']} MiB"),
            Fact("Disk", f"{runtime['disk_gib']} GiB"),
            Fact("Build network", _network(by_policy, spec["network"]["build"])),
            Fact("Run network", _network(by_policy, spec["network"]["run"])),
            Fact(
                "Job timeout",
                f"{limits['job_timeout_seconds']}s · {format.fine(limits['job_timeout_seconds'])}",
            ),
            Fact("Max jobs", f"{limits['max_jobs']} at once"),
            Fact("Output", f"{limits['output_bytes'] // 1024} KiB per job"),
        ],
        recipe=profile.get("recipe") or "",
        recipe_digest=_digest(spec.get("recipe")).upper(),
        named=[Named(p["id"], policy_name(p), _skills(p, profile["name"])) for p in named],
        branches=branch_rows(held, runners, now),
    )


@dataclass(frozen=True)
class Form:
    mode: Mode
    name: str = ""
    profile_id: str = ""
    values: dict[str, str] = field(default_factory=lambda: dict(NEW))

    @property
    def title(self) -> str:
        return f"Edit {self.name}" if self.mode == "edit" else "New sandbox profile"

    @property
    def action(self) -> str:
        return f"/sandboxes/{self.profile_id}/edit" if self.mode == "edit" else "/sandboxes/new"

    @property
    def submit(self) -> str:
        return "Save sandbox profile" if self.mode == "edit" else "Create sandbox profile"

    def spec(self, images: list[Row]) -> Row:
        chosen = self.values["image"]
        image = next((row for row in sandbox_images(images) if row["id"] == chosen), None)
        if image is None:
            raise FormError("pick a sandbox image")
        return {
            "image": {"id": image["id"], "digest": image["digest"]},
            "recipe": self.values["recipe"] or None,
            "runtime": {
                name: _number(self.values, name) for name in ("cpu", "memory_mib", "disk_gib")
            },
            "network": {
                "build": {"policy": self.values["build"] or None},
                "run": {"policy": self.values["run"] or None},
            },
            "limits": {
                name: _number(self.values, name)
                for name in ("job_timeout_seconds", "max_jobs", "output_bytes")
            },
        }


def _number(values: dict[str, str], name: str) -> int:
    value = values[name]
    if not (value.isascii() and value.isdigit()) or len(value) > 12:
        raise FormError(f"{NUMBERS[name]} must be a whole number")
    return int(value)


def new_form() -> Form:
    return Form("new")


def edit_form(profile: Row) -> Form:
    spec = profile["spec"]
    values = {
        "image": spec["image"]["id"],
        "recipe": profile.get("recipe") or "",
        **{name: str(spec["runtime"][name]) for name in ("cpu", "memory_mib", "disk_gib")},
        "build": spec["network"]["build"]["policy"] or "",
        "run": spec["network"]["run"]["policy"] or "",
        **{
            name: str(spec["limits"][name])
            for name in ("job_timeout_seconds", "max_jobs", "output_bytes")
        },
    }
    return Form("edit", profile["name"], profile["id"], values)


# A recipe keeps its own whitespace: the digest names the script exactly as typed.
def read_form(mode: Mode, fields: dict[str, str], profile: Row | None = None) -> Form:
    values = {name: fields.get(name, NEW[name]).strip() for name in NEW}
    values["recipe"] = fields.get("recipe", "").replace("\r\n", "\n")
    if mode == "edit" and profile is not None:
        return Form("edit", profile["name"], profile["id"], values)
    return Form("new", fields.get("name", "").strip(), values=values)


def sandbox_images(images: list[Row]) -> list[Row]:
    return [image for image in images if SANDBOX_TAG in image_tags(image)]


def image_options(form: Form, images: list[Row]) -> list[Option]:
    chosen = form.values["image"]
    options = [
        Option(image["id"], f"{image['id']} · v{image['version']}", image["id"] == chosen)
        for image in sandbox_images(images)
    ]
    if not any(option.selected for option in options):
        empty = "pick a sandbox image" if options else "no sandbox image registered"
        options.insert(0, Option("", empty, True))
    return options


def network_options(form: Form, name: str, policies: list[Row]) -> list[Option]:
    chosen = form.values[name]
    return [Option("", CLOSED, chosen == "")] + [
        Option(policy["id"], policy_label(policy), policy["id"] == chosen)
        for policy in policies
        if policy["kind"] == "network"
    ]


# What an a2a policy form offers: every sandbox profile by name, with its image.
def choices(profiles: list[Row]) -> dict[str, str]:
    return {profile["name"]: profile["spec"]["image"]["id"] for profile in profiles}


def links(state: str, branches: str, query: str) -> str:
    params = [] if state == "all" else [f"state={state}"]
    params += [] if branches == "all" else [f"branches={branches}"]
    params += [f"q={quote(query)}"] if query else []
    return "/sandboxes" + ("?" + "&".join(params) if params else "")


# Worded like the api's refusal, so the popup reads alike before and after a race.
def busy_note(profile: Row, policies: list[Row]) -> str:
    names = {policy["id"]: policy_name(policy) for policy in policies}
    named = ", ".join(names.get(policy_id, policy_id) for policy_id in profile["policies"])
    return f"Refused: a2a policy {named} names this sandbox profile. Delete that policy first."
