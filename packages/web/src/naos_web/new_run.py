from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Any, Literal
from uuid import uuid4

from naos_web.client import Choices
from naos_web.harness import DEFAULT, HARNESSES, harness_of

Row = dict[str, Any]
Mode = Literal["update", "new"]
AUTO = "auto"
POLICY_KINDS = (
    ("mounts", "mount"),
    ("network", "network"),
    ("shell", "shell"),
    ("mcp", "mcp"),
    ("model", "model"),
    ("a2a", "a2a"),
    ("browser", "browser"),
)
MERGE_NOTES = {
    "never": "never: changes are kept out of the workspace",
    "ask": "ask: changes wait in WAITING_MERGE for approval",
    "always": "always: changes merge into the workspace once collected",
}
NEW_PROFILE: dict[str, str] = {
    "harness": DEFAULT,
    "cpu": "2",
    "memory_mib": "4096",
    "disk_gib": "20",
    "timeout": "3600",
    "merge": "ask",
    "mounts": "",
    "network": "",
    "shell": "",
    "mcp": "",
    "model": "",
    "a2a": "",
    "browser": "",
}
FIELDS = tuple(NEW_PROFILE)
NUMBERS = {"cpu": "vCPU", "memory_mib": "MiB", "disk_gib": "GiB", "timeout": "s"}
LABELS = {
    "harness": "Agent",
    "cpu": "CPU",
    "memory_mib": "Memory",
    "disk_gib": "Disk",
    "timeout": "Timeout",
    "merge": "Merge",
    "mounts": "Mounts",
    "network": "Network",
    "shell": "Shell",
    "mcp": "MCP",
    "model": "Model",
    "a2a": "A2A",
    "browser": "Browser",
}
REQUIRED = {"model": "required · a run needs a model policy"}


class FormError(ValueError):
    """The form carries a value the dialog cannot turn into a spec."""


def peer_target(peer: Any) -> str:
    if "run" in peer:
        return f"run {peer['run']}"
    return f"agent {peer['agent']}" if "agent" in peer else str(peer["sandbox"])


# The api leaves an unset a2a policy out of a spec, so the older five read alike.
def policy_ref(spec: Row, name: str) -> str | None:
    ref: str | None = spec.get(name, {}).get("policy")
    return ref


def values_of(spec: Row) -> dict[str, str]:
    runtime = spec["runtime"]
    values = {
        "harness": harness_of(spec),
        "cpu": str(runtime["cpu"]),
        "memory_mib": str(runtime["memory_mib"]),
        "disk_gib": str(runtime["disk_gib"]),
        "timeout": str(spec["timeout"]),
        "merge": str(spec["merge"]["policy"]),
    }
    for name, _ in POLICY_KINDS:
        values[name] = policy_ref(spec, name) or ""
    return values


def _number(values: Mapping[str, str], name: str) -> int:
    try:
        return int(values[name])
    except ValueError as err:
        raise FormError(f"{LABELS[name]} must be a whole number") from err


def spec_of(values: Mapping[str, str]) -> Row:
    return {
        "harness": values["harness"],
        "runtime": {
            "cpu": _number(values, "cpu"),
            "memory_mib": _number(values, "memory_mib"),
            "disk_gib": _number(values, "disk_gib"),
        },
        **{name: {"policy": values[name] or None} for name, _ in POLICY_KINDS},
        "merge": {"policy": values["merge"]},
        "timeout": _number(values, "timeout"),
    }


def run_spec_of(values: Mapping[str, str]) -> Row:
    if not values["model"]:
        raise FormError("a run needs a model policy")
    return spec_of(values)


@dataclass(frozen=True)
class Draft:
    """What the dialog has gathered so far; it travels between steps in hidden fields."""

    key: str
    profile: str = ""
    values: dict[str, str] = field(default_factory=lambda: dict(NEW_PROFILE))
    image: str = AUTO
    runner: str = AUTO
    mode: Mode = "update"
    name: str = ""

    @classmethod
    def fresh(cls) -> "Draft":
        return cls(key=uuid4().hex)

    @classmethod
    def of(cls, form: Mapping[str, str]) -> "Draft":
        key = form.get("key") or uuid4().hex
        values = {name: form.get(name, NEW_PROFILE[name]).strip() for name in FIELDS}
        mode: Mode = "new" if form.get("mode") == "new" else "update"
        return cls(
            key=key,
            profile=form.get("profile", ""),
            values=values,
            image=form.get("image") or AUTO,
            runner=form.get("runner") or AUTO,
            mode=mode,
            name=form.get("name", "").strip(),
        )

    def based_on(self, profile: Row | None) -> "Draft":
        return replace(self, values=values_of(profile["spec"]) if profile else dict(NEW_PROFILE))

    def edited(self, profile: Row | None) -> list[str]:
        if profile is None:
            return []
        base = values_of(profile["spec"])
        return [name for name in FIELDS if self.values[name] != base[name]]

    @property
    def hidden(self) -> dict[str, str]:
        return {
            "key": self.key,
            "profile": self.profile,
            **self.values,
            "image": self.image,
            "runner": self.runner,
        }


def usage(profile: Row) -> str:
    if profile["active_runs"]:
        return f"{profile['active_runs']} active"
    return "never used" if profile["last_run_at"] is None else "idle"


def runtime_line(spec: Row) -> str:
    runtime = spec["runtime"]
    return (
        f"{runtime['cpu']} cpu · {runtime['memory_mib']} MiB · "
        f"{runtime['disk_gib']} GiB · {spec['timeout']}s · {spec['merge']['policy']}"
    )


def short(identifier: str) -> str:
    return f"{identifier[:12]}\u2026" if len(identifier) > 13 else identifier


def policy_name(policy: Row) -> str:
    return str(policy.get("name") or policy["id"])


def policy_label(policy: Row) -> str:
    return f"{policy.get('name') or short(policy['id'])} \u00b7 {_policy_detail(policy)}"


# Labels read the resolved document; a credential is named by the policy, its value never is.
def _policy_detail(policy: Row) -> str:
    document = policy["document"]
    kind = policy["kind"]
    if kind == "mount":
        workdir = document["workdir"]
        mount = next((m for m in document["mounts"] if m["guest_path"] == workdir), None)
        if mount is None:
            return PurePosixPath(workdir).name
        path = PurePosixPath(mount["host_path"])
        return f"{path.parent.name}/{path.name} · {mount['mode']} workspace"
    if kind == "network":
        return f"allowlist · {len(document['allow'])} hosts"
    if kind == "shell":
        return f"{len(document['allow'])} capabilities"
    if kind == "model":
        return ", ".join(model for item in document["providers"] for model in item["models"])
    if kind == "a2a":
        parts = [f"{peer['name']} \u2192 {peer_target(peer)}" for peer in document["peers"]]
        if serve := document.get("serve"):
            parts.append(f"serves {serve['name']}")
        return ", ".join(parts)
    if kind == "browser":
        network = "with network" if document["network"]["policy"] else "no network"
        return f"{document['image']['id']} \u00b7 {network}"
    if kind != "mcp":
        return str(kind)
    names = sorted({rule["server"] for rule in document["rules"]})
    return f"{len(names)} servers · {', '.join(names)}"


def image_label(image: Row) -> str:
    return f"{image['id']} · v{image['version']}"


def digest_note(image: Row) -> str:
    digest = image["digest"].removeprefix("sha256:")
    return f"sha256:{digest[:4]}\u2026{digest[-4:]} · pinned by digest"


def resolve_image(images: list[Row], choice: str) -> Row | None:
    if choice == AUTO:
        return images[0] if images else None
    return next((image for image in images if image["id"] == choice), None)


@dataclass(frozen=True)
class Option:
    value: str
    label: str
    selected: bool


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    value: str
    unit: str = ""
    edited: bool = False
    hint: str = ""
    options: list[Option] = field(default_factory=list)
    error: str = ""


def _stated(image: Row | None) -> set[str] | None:
    if image is None or image.get("agents") is None:
        return None
    return {agent["name"] for agent in image["agents"]}


# The agents of the image; one it lacks stays only when chosen, so the choice shows why it fails.
def harness_options(chosen: str, image: Row | None = None) -> list[Option]:
    stated = _stated(image)
    return [
        Option(
            name,
            label if stated is None or name in stated else f"{label} \u00b7 not in this image",
            name == chosen,
        )
        for name, label in HARNESSES.items()
        if stated is None or name in stated or name == chosen
    ]


def _harness_hint(chosen: str, image: Row | None) -> str:
    stated = _stated(image)
    if stated is None or chosen in stated:
        return ""
    return f"image {image_label(image) if image else ''} has no {HARNESSES.get(chosen, chosen)}"


def _profile_hint(name: str, base: Mapping[str, str] | None, labels: Mapping[str, str]) -> str:
    if base is None:
        return ""
    value = base[name]
    unit = NUMBERS.get(name, "")
    shown = labels.get(value, value) or "none"
    return f"profile: {shown} {unit}".rstrip()


def _providers_hint(policy: Row | None) -> str:
    if policy is None or policy["kind"] != "model":
        return ""
    return "\n".join(
        f"{item['name']} \u00b7 {item['api']}: {', '.join(item['models'])}"
        for item in policy["document"]["providers"]
    )


def configure_fields(draft: Draft, profile: Row | None, choices: Choices) -> dict[str, Field]:
    base = values_of(profile["spec"]) if profile else None
    edited = set(draft.edited(profile))
    labels = {policy["id"]: policy_label(policy) for policy in choices.policies}
    by_id = {policy["id"]: policy for policy in choices.policies}
    fields: dict[str, Field] = {}
    for name, unit in NUMBERS.items():
        fields[name] = Field(
            name=name,
            label=LABELS[name],
            value=draft.values[name],
            unit=unit,
            edited=name in edited,
            hint=_profile_hint(name, base, labels) if name in edited else "",
        )
    image = resolve_image(choices.images, draft.image)
    chosen = draft.values["harness"]
    fields["harness"] = Field(
        name="harness",
        label=LABELS["harness"],
        value=chosen,
        edited="harness" in edited,
        hint=_harness_hint(chosen, image)
        or (_profile_hint("harness", base, HARNESSES) if "harness" in edited else ""),
        options=harness_options(chosen, image),
    )
    fields["timeout"] = replace(fields["timeout"], hint=fields["timeout"].hint or "60 \u2013 86400")
    for name, kind in POLICY_KINDS:
        chosen = draft.values[name]
        options = [Option("", "none", chosen == "")] + [
            Option(policy["id"], labels[policy["id"]], policy["id"] == chosen)
            for policy in choices.policies
            if policy["kind"] == kind
        ]
        fields[name] = Field(
            name=name,
            label=LABELS[name],
            value=chosen,
            edited=name in edited,
            hint=_profile_hint(name, base, labels)
            if name in edited
            else _providers_hint(by_id.get(chosen)),
            options=options,
            error=REQUIRED.get(name, ""),
        )
    fields["merge"] = Field(
        name="merge",
        label=LABELS["merge"],
        value=draft.values["merge"],
        edited="merge" in edited,
        hint=MERGE_NOTES.get(draft.values["merge"], ""),
        options=[Option(mode, mode, mode == draft.values["merge"]) for mode in MERGE_NOTES],
    )
    return fields


def image_field(draft: Draft, images: list[Row]) -> Field:
    resolved = resolve_image(images, draft.image)
    newest = f"auto · newest: {image_label(images[0])}" if images else "auto"
    return Field(
        name="image",
        label="Image",
        value=draft.image,
        hint=digest_note(resolved) if resolved else "no registered image",
        options=[Option(AUTO, newest, draft.image == AUTO)]
        + [Option(image["id"], image_label(image), image["id"] == draft.image) for image in images],
    )


def runner_field(draft: Draft, runners: list[Row]) -> Field:
    live = [runner for runner in runners if runner["status"] == "live"]
    names = ", ".join(runner["name"] for runner in live)
    return Field(
        name="runner",
        label="Runner",
        value=draft.runner,
        hint=f"any live runner with a free slot · {names}" if names else "no live runner yet",
        options=[Option(AUTO, AUTO, draft.runner == AUTO)]
        + [Option(r["id"], r["name"], r["id"] == draft.runner) for r in live],
    )


@dataclass(frozen=True)
class Change:
    label: str
    change: str


def changes(draft: Draft, profile: Row | None, policies: list[Row]) -> list[Change]:
    if profile is None:
        return []
    base = values_of(profile["spec"])
    labels = HARNESSES | {policy["id"]: policy_label(policy) for policy in policies}
    rows = []
    for name in draft.edited(profile):
        before = labels.get(base[name], base[name]) or "none"
        after = labels.get(draft.values[name], draft.values[name]) or "none"
        unit = f" {NUMBERS[name]}" if name in NUMBERS else ""
        rows.append(Change(LABELS[name], f"{before} \u2192 {after}{unit}"))
    return rows


def update_lock(profile: Row | None) -> str:
    if profile is None or profile["active_run"] is None:
        return ""
    run = profile["active_run"]
    return (
        f"Update {profile['name']} is off: #{run['seq']} is {run['status']} on it. "
        "It frees once no run is active"
    )
