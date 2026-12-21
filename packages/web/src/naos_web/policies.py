import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal

from naos_web import format
from naos_web.client import Row
from naos_web.harness import APIS, HARNESSES
from naos_web.new_run import FormError, Option, peer_target, policy_label, policy_name, short
from naos_web.pages import Summary, TileValue, Tone
from naos_web.profiles import ProfileRow, holders, profile_rows, summary_of
from naos_web.rows import Fact, RunRow, run_rows
from naos_web.sandboxes import sandbox_images

Kind = Literal["mount", "network", "shell", "mcp", "model", "a2a", "browser"]
KINDS: tuple[Kind, ...] = ("mount", "network", "shell", "mcp", "model", "a2a", "browser")
KIND_OF: dict[str, Kind] = {kind: kind for kind in KINDS}
KIND_LABELS: dict[Kind, str] = {
    "mount": "Mount",
    "network": "Network",
    "shell": "Shell",
    "mcp": "MCP",
    "model": "Model",
    "a2a": "A2A",
    "browser": "Browser",
}
TAGS: dict[Kind, str] = {
    "mount": "mnt",
    "network": "net",
    "shell": "sh",
    "mcp": "mcp",
    "model": "mdl",
    "a2a": "a2a",
    "browser": "brw",
}
GUEST_HOME = "/home/naos/"
MAX_RULES = 64
MAX_DIGITS = 18
MAX_HOME = 32
MAX_MCP_RULES = 256
MAX_GRANTS = 64
RESOURCE = re.compile(r"^[a-z][a-z0-9+.-]*:")
EFFECTS = ("allow", "deny")
MAX_PROVIDERS = 16
CAPABILITIES: dict[str, str] = {
    "read_file": "read a file under a mount",
    "list_dir": "list a directory",
    "grep": "search file contents",
    "git_status": "status of a repository",
    "git_diff": "diff of a repository",
}
SKILLS: dict[str, str] = {
    "exec": "run a command in the sandbox",
    "read_file": "read a file the sandbox holds",
    "http": "call a URL its run network allows",
    "reset": "throw the sandbox away and start a fresh one",
}
PEER_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
PEER_RULE = "a peer name is 1-32 lowercase letters, digits and dashes, starting with a letter"
MAX_TASKS = "4"
MAX_AGENT_PEERS = 8
SERVE_TASKS = "1"
SERVE_TIMEOUT = "600"
SERVE_RULE = "a served name is 1-32 lowercase letters, digits and dashes, starting with a letter"
MAX_CALLERS = 16
KIB = 1024
# The form asks for KiB; the document stores the limits in bytes.
BROWSER_NEW: dict[str, str] = {
    "image": "",
    "network": "",
    "cpu": "2",
    "memory_mib": "2048",
    "disk_gib": "4",
    "call_timeout_seconds": "30",
    "snapshot_kib": "256",
    "screenshot_kib": "512",
}
BROWSER_NUMBERS = {
    "cpu": "CPU",
    "memory_mib": "memory",
    "disk_gib": "disk",
    "call_timeout_seconds": "call timeout",
    "snapshot_kib": "snapshot limit",
    "screenshot_kib": "screenshot limit",
}
PROTOCOLS = ("any", "http", "https")
MODES = ("ro", "rw")
DIALECTS = ("openai", "anthropic", "gemini")
# The gateway appends /v1/... to the URL, so each default is the vendor's bare origin.
DIALECT_URLS = {
    "openai": "https://api.openai.com",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
}
# Offered under the Models field of a provider; any other name can still be typed.
MODEL_SUGGESTIONS = {
    "openai": ("gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.6-astra"),
    "anthropic": (
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-fable-5-1",
        "claude-haiku-5-5",
    ),
    "gemini": (
        "gemini-3.1-flash-lite",
        "gemini-3.1-pro-preview",
        "gemini-3-flash-preview",
        "gemini-3.5-flash",
        "gemini-2.5-pro",
        "gemma-4-31b-it",
        "gemma-4-26b-a4b-it",
    ),
}
PROVIDER_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PROVIDER_RULE = "a provider name is 1-32 lowercase letters, digits and dashes, no leading dash"
SECRET_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
CREDENTIAL_RULE = (
    "a credential is the name of a secret: 1-64 lowercase letters, digits, dots, dashes "
    "and underscores"
)
POLICY_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
POLICY_NAME_RULE = "a policy name is 1-64 lowercase letters, digits, dots, dashes and underscores"
GREEK = [
    "alpha",
    "beta",
    "gamma",
    "delta",
    "epsilon",
    "zeta",
    "eta",
    "theta",
    "iota",
    "kappa",
    "lambda",
    "mu",
    "nu",
    "xi",
    "omicron",
    "pi",
    "rho",
    "sigma",
    "tau",
    "upsilon",
    "phi",
    "chi",
    "psi",
    "omega",
]
MAX_INPUT = "2000000"
MAX_OUTPUT = "200000"


def _plural(count: int, word: str, words: str = "") -> str:
    return f"{count} {word}" if count == 1 else f"{count} {words or word + 's'}"


def _digest(digest: str, head: int = 8, tail: int = 6) -> str:
    return f"sha256 {digest[:head]}\u2026{digest[-tail:]}"


def _stamp(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M")


def _used(policy: Row) -> bool:
    return bool(policy["profiles"]) or policy["runs_total"] > 0


def _secret_names(policies: list[Row]) -> list[str]:
    return sorted(
        {
            holder["credential"]
            for policy in policies
            for holder in holders(policy)
            if holder.get("credential")
        }
    )


def secret_names(policy: Row) -> list[str]:
    named = _secret_names([policy])
    return sorted({*named, *granted(policy["document"])}) if policy["kind"] == "mcp" else named


def shelf(policies: list[Row]) -> Summary:
    count = {kind: sum(policy["kind"] == kind for policy in policies) for kind in KINDS}
    secrets = len(_secret_names([policy for policy in policies if policy["kind"] == "mcp"]))
    providers = sum(len(p["document"]["providers"]) for p in policies if p["kind"] == "model")
    kinds = sum(1 for kind in KINDS if count[kind])
    return Summary(
        subtitle=(
            f"{_plural(len(policies), 'policy', 'policies')} \u00b7 {_plural(kinds, 'kind')} "
            f"\u00b7 {sum(_used(policy) for policy in policies)} in use"
        ),
        values={
            "mount": TileValue(str(count["mount"]), "workspace and home mounts"),
            "network": TileValue(str(count["network"]), "egress allowlists"),
            "shell": TileValue(str(count["shell"]), "capability sets"),
            "mcp": TileValue(str(count["mcp"]), f"{_plural(secrets, 'secret')} named, never shown"),
            "model": TileValue(
                str(count["model"]), f"{_plural(providers, 'provider')}, keys never shown"
            ),
            "a2a": TileValue(str(count["a2a"]), "sandbox and remote agent peers"),
            "browser": TileValue(str(count["browser"]), "a browser VM per Run"),
        },
    )


def _document_note(policy: Row) -> str:
    document, kind = policy["document"], policy["kind"]
    if kind == "mount":
        home = document["mounts"][1:]
        modes = sorted({mount["mode"] for mount in home})
        if not home:
            return "no home mount"
        return f"+ {_plural(len(home), 'home mount')} \u00b7 {'/'.join(modes)}"
    if kind == "network":
        return f"{len(document['allow'])} allow \u00b7 {len(document['deny'])} deny"
    if kind == "shell":
        return f"{len(document['allow'])} of {len(CAPABILITIES)} capabilities"
    if kind == "model":
        return (
            f"{format.grouped(document['max_input_tokens'])} input \u00b7 "
            f"{format.grouped(document['max_output_tokens'])} output tokens per run"
        )
    if kind == "a2a":
        note = f"max {_plural(document['max_tasks'], 'task')} open"
        serve = document.get("serve")
        return f"serves {serve['name']} \u00b7 {note}" if serve else note
    if kind == "browser":
        runtime, limits = document["runtime"], document["limits"]
        return (
            f"{runtime['cpu']} cpu \u00b7 {runtime['memory_mib']} MiB \u00b7 "
            f"{limits['call_timeout_seconds']}s a call"
        )
    counts: dict[str, int] = {}
    for rule in document["rules"]:
        counts[rule["server"]] = counts.get(rule["server"], 0) + 1
    return " \u00b7 ".join(f"{name} {_plural(count, 'rule')}" for name, count in counts.items())


def _usage(policy: Row) -> tuple[str, str]:
    profiles, total, opened = policy["profiles"], policy["runs_total"], policy["runs_open"]
    used = _plural(len(profiles), "profile") if profiles else "no profile"
    if not total:
        return used, "never used"
    runs = _plural(total, "run")
    return used, f"{runs} \u00b7 {opened} open" if opened else runs


@dataclass(frozen=True)
class PolicyRow:
    id: str
    name: str
    named: bool
    digest: str
    kind: Kind
    tag: str
    tone: Tone
    document: str
    document_note: str
    used: str
    used_note: str
    created: str
    created_note: str


def policy_rows(policies: list[Row], now: int) -> list[PolicyRow]:
    rows = []
    # A kind this web cannot draw yet is left out rather than failing the page.
    for policy in (policy for policy in policies if policy["kind"] in KIND_OF):
        used, used_note = _usage(policy)
        rows.append(
            PolicyRow(
                id=policy["id"],
                name=policy_name(policy),
                named=bool(policy.get("name")),
                digest=_digest(policy["digest"]),
                kind=policy["kind"],
                tag=TAGS[policy["kind"]],
                tone="green" if _used(policy) else "faint",
                document=summary_of(policy),
                document_note=_document_note(policy),
                used=used,
                used_note=used_note,
                created=format.ago(policy["created_at"], now),
                created_note=_stamp(policy["created_at"]),
            )
        )
    return rows


@dataclass(frozen=True)
class Cell:
    text: str
    mono: bool = False
    faint: bool = False


@dataclass(frozen=True)
class Table:
    title: str
    columns: tuple[str, ...]
    rows: list[list[Cell]]
    empty: str
    note: str


@dataclass(frozen=True)
class Capability:
    name: str
    note: str
    granted: bool


# A shell policy grants capabilities and an a2a policy grants its peer skills; both read alike.
def _capabilities(policy: Row) -> list[Capability]:
    document, kind = policy["document"], policy["kind"]
    if kind == "shell":
        return [
            Capability(name, note, name in document["allow"]) for name, note in CAPABILITIES.items()
        ]
    if kind == "a2a":
        granted = {skill for peer in document["peers"] for skill in peer.get("skills", [])}
        return [Capability(name, note, name in granted) for name, note in SKILLS.items()]
    return []


def _peer(document: Row) -> str:
    return ", ".join(
        f"PEER {peer['name']} \u2192 {peer_target(peer)}" for peer in document["peers"]
    )


@dataclass(frozen=True)
class McpRule:
    index: int
    effect: str
    server: str
    target: str
    budget: str
    note: str


@dataclass(frozen=True)
class Server:
    name: str
    external: bool
    rules: str
    note: str


@dataclass(frozen=True)
class Grant:
    name: str
    state: str
    rule: str


@dataclass(frozen=True)
class Provider:
    name: str
    url: str
    api: str
    models: str
    credential: str
    limits: str
    tools: str
    subscription: bool


@dataclass(frozen=True)
class PolicyDetail:
    id: str
    name: str
    named: bool
    kind: Kind
    tag: str
    tone: Tone
    pill: str
    pill_tone: Tone
    meta: list[str]
    tables: list[Table]
    workdir: str
    capabilities: list[Capability]
    peer: str
    serve: list[Fact]
    browser: list[Fact]
    rules: list[McpRule]
    servers: list[Server]
    grants: list[Grant]
    listing: bool
    providers: list[Provider]
    budget: list[Fact]
    starts: list[Fact]
    canonical: str
    canonical_note: str
    identity: list[Fact]
    enforcement: list[Fact]
    enforcement_note: str
    secrets: list[Fact]


def _rule_rows(rules: list[Row]) -> list[list[Cell]]:
    return [
        [
            Cell(rule["protocol"] or "any", mono=True),
            Cell(rule["host"] or format.DASH, faint=not rule["host"]),
            Cell(rule["ip"] or format.DASH, mono=bool(rule["ip"]), faint=not rule["ip"]),
        ]
        for rule in rules
    ]


def _network_tables(document: Row) -> list[Table]:
    allow, deny = document["allow"], document["deny"]
    columns = ("PROTOCOL", "HOST", "IP")
    return [
        Table(
            f"ALLOW \u00b7 {_plural(len(allow), 'RULE', 'RULES')}",
            columns,
            _rule_rows(allow),
            "no allow rule",
            "A rule matches when every field it sets matches. An address belongs in ip and is "
            "compared with what the host resolves to.",
        ),
        Table(
            f"DENY \u00b7 {_plural(len(deny), 'RULE', 'RULES')}",
            columns,
            _rule_rows(deny),
            "no deny rule",
            "Everything the allow list does not match is denied; "
            "a deny rule narrows an allow rule.",
        ),
    ]


def _mount_tables(document: Row) -> list[Table]:
    mounts = document["mounts"]
    return [
        Table(
            f"MOUNTS \u00b7 {len(mounts)}",
            ("HOST", "GUEST", "MODE"),
            [
                [
                    Cell(mount["host_path"], mono=True),
                    Cell(mount["guest_path"], mono=True),
                    Cell(mount["mode"], mono=True, faint=True),
                ]
                for mount in mounts
            ],
            "no mount",
            "The workspace reaches the guest read-only over virtiofs; in rw mode its writes land "
            "on a disk of their own and come back only through a merge.",
        )
    ]


def _budget_of(rule: Row) -> str:
    limits = []
    if rule.get("max_calls_per_minute"):
        limits.append(f"{rule['max_calls_per_minute']} calls/min")
    if rule.get("max_calls"):
        limits.append(f"{rule['max_calls']} calls per Run")
    return " \u00b7 ".join(limits)


def _constraint(name: str, constraint: Row) -> str:
    if "equals" in constraint:
        value = constraint["equals"]
        return f"{name} equals {value if isinstance(value, str) else json.dumps(value)}"
    if "prefix" in constraint:
        return f"{name} starts with {constraint['prefix']}"
    if "regex" in constraint:
        return f"{name} matches {constraint['regex']}"
    enum = constraint["schema"].get("enum")
    if isinstance(enum, list):
        return f"{name} in {', '.join(str(item) for item in enum)}"
    return f"{name} matches a schema"


def _overlaps(rule: Row, other: Row) -> bool:
    first, second = rule.get("tool"), other.get("tool")
    if not isinstance(first, str) or not isinstance(second, str):
        return False
    return _reaches(first, second) or _reaches(second, first)


def _reaches(pattern: str, tool: str) -> bool:
    """Whether `pattern` names a tool that `tool` names too; a trailing * names a prefix."""
    if pattern in ("*", tool):
        return True
    if not pattern.endswith("*"):
        return False
    stem = pattern[:-1]
    return tool.startswith(stem) or (tool.endswith("*") and stem.startswith(tool[:-1]))


def _rule_note(index: int, rule: Row, rules: list[Row]) -> str:
    words = [_constraint(name, item) for name, item in (rule.get("arguments") or {}).items()]
    if rule["effect"] == "deny":
        won = [
            str(at)
            for at, other in enumerate(rules)
            if at != index
            and other["effect"] == "allow"
            and other["server"] == rule["server"]
            and _overlaps(rule, other)
        ]
        if won:
            words.append(f"deny wins over rule {', '.join(won)}")
    return " \u00b7 ".join(words)


def mcp_rules(document: Row) -> list[McpRule]:
    rules = document["rules"]
    return [
        McpRule(
            index=index,
            effect=rule["effect"],
            server=rule["server"],
            target=rule["tool"] if "tool" in rule else f"resource {rule['resource']}",
            budget=_budget_of(rule),
            note=_rule_note(index, rule, rules),
        )
        for index, rule in enumerate(rules)
    ]


def granted(document: Row) -> list[str]:
    return sorted({rule["arguments"]["name"]["equals"] for rule in _grants(document)})


def _grants(document: Row) -> list[Row]:
    return [
        rule
        for rule in document["rules"]
        if rule["server"] == "secrets" and rule["effect"] == "allow" and rule.get("tool") == "get"
    ]


def _lists(rule: Row) -> bool:
    return rule["server"] == "secrets" and rule["effect"] == "allow" and rule.get("tool") == "list"


def listing(document: Row) -> bool:
    return any(_lists(rule) for rule in document["rules"])


# The limits are the catalog's, as it holds them now; a built-in server lists the tools it serves.
def _servers(policy: Row) -> list[Server]:
    servers = []
    for server in holders(policy):
        external = server.get("kind") != "built-in"
        tools = dict.fromkeys(rule.get("tool") or rule["resource"] for rule in server["rules"])
        note = " \u00b7 ".join(tools)
        if external:
            note = "not in the catalog"
            if server.get("timeout_seconds") is not None:
                note = f"{server['timeout_seconds']}s \u00b7 {server['max_calls_per_minute']}/min"
        rules = _plural(len(server["rules"]), "rule")
        servers.append(Server(server["name"], external, rules, note))
    return servers


def grants(document: Row, secrets: dict[str, Row | None], now: int) -> list[Grant]:
    rules = document["rules"]
    found = []
    for rule in _grants(document):
        reads = f"{rule['max_calls']} reads per Run" if rule.get("max_calls") else "no budget"
        name = rule["arguments"]["name"]["equals"]
        found.append(
            Grant(name, _state(secrets.get(name), now), f"rule {rules.index(rule)} \u00b7 {reads}")
        )
    return found


def _providers(document: Row) -> list[Provider]:
    return [
        Provider(
            name=provider["name"],
            url=provider["url"],
            api=provider["api"],
            models=" \u00b7 ".join(provider["models"]),
            credential=provider["credential"],
            limits=(
                f"{provider['timeout_seconds']}s timeout \u00b7 "
                f"{provider['max_requests_per_minute']} requests/min"
            ),
            tools=", ".join(provider.get("provider_tools", [])),
            subscription=bool(provider.get("subscription")),
        )
        for provider in document["providers"]
    ]


def _budget(document: Row) -> list[Fact]:
    return [
        Fact("Input tokens", format.grouped(document["max_input_tokens"])),
        Fact("Output tokens", format.grouped(document["max_output_tokens"])),
    ]


def _starts(document: Row) -> list[Fact]:
    serving = {model: p["name"] for p in document["providers"] for model in p["models"]}
    return [
        Fact(
            f"{HARNESSES.get(agent, agent)} \u00b7 {agent}",
            f"{model} \u00b7 {serving.get(model, '')}",
        )
        for agent, model in document.get("start", {}).items()
    ]


def _network_label(policy_id: str | None, networks: dict[str, Row]) -> str:
    if policy_id is None:
        return "none \u00b7 reaches no host"
    network = networks.get(policy_id)
    if network is None:
        return short(policy_id)
    return f"{policy_name(network)} \u00b7 {_egress(network['document'])}"


def _browser(document: Row, networks: dict[str, Row]) -> list[Fact]:
    image, runtime, limits = document["image"], document["runtime"], document["limits"]
    digest = image["digest"].removeprefix("sha256:")
    return [
        Fact("image", f"{image['id']} \u00b7 sha256 {digest[:4]}\u2026{digest[-4:]}"),
        Fact(
            "runtime",
            f"{runtime['cpu']} CPU \u00b7 {runtime['memory_mib']} MiB \u00b7 "
            f"{runtime['disk_gib']} GiB",
        ),
        Fact("network", _network_label(document["network"]["policy"], networks)),
        Fact(
            "limits",
            f"{limits['call_timeout_seconds']} s a call \u00b7 "
            f"{limits['snapshot_bytes'] // KIB} KiB snapshot \u00b7 "
            f"{limits['screenshot_bytes'] // KIB} KiB screenshot",
        ),
    ]


def _egress(document: Row) -> str:
    allow = document["allow"]
    if not allow:
        return "none"
    protocols = sorted({rule["protocol"] or "any" for rule in allow})
    hosts = {rule["host"] for rule in allow if rule["host"]}
    scheme = f"{protocols[0]} only" if len(protocols) == 1 else "/".join(protocols)
    return f"{scheme} \u00b7 {_plural(len(hosts), 'host')}"


def _enforcement(policy: Row, networks: dict[str, Row]) -> tuple[list[Fact], str]:
    document, kind = policy["document"], policy["kind"]
    if kind == "browser":
        network = document["network"]["policy"]
        return [
            Fact("Gate", "browser gate"),
            Fact("Egress", f"own port \u00b7 {_network_label(network, networks)}"),
            Fact("Reaches the runner", "image and network resolved"),
            Fact("Operator", "may watch and take over"),
        ], (
            "A Run takes this policy as it stands when it is created and boots the browser VM "
            "on the agent's first browser call. Nothing in it outlives the Run."
        )
    if kind == "network":
        return [
            Fact("Gate", "network gate"),
            Fact("Reaches the runner", "as a snapshot"),
            Fact("Egress", _egress(document)),
        ], (
            "A Run carries the resolved document from the moment it starts; nothing created "
            "later reaches it."
        )
    if kind == "mount":
        workspace, home = document["mounts"][0], document["mounts"][1:]
        return [
            Fact("Workspace", "virtiofs \u00b7 read-only share"),
            Fact("Writes", "upper disk \u00b7 merge" if workspace["mode"] == "rw" else "none"),
            Fact("Home entries", "shell gate \u00b7 read-only" if home else "none"),
        ], "The host never receives a write from the guest directly."
    if kind == "shell":
        return [
            Fact("Gate", "shell gate"),
            Fact("Serves", "the mount policy roots"),
            Fact("Reaches the runner", "as a snapshot"),
        ], "A capability the policy does not grant is refused and audited."
    if kind == "a2a":
        peers = document["peers"]
        sandboxes = ", ".join(peer["sandbox"] for peer in peers if "sandbox" in peer)
        agents = ", ".join(peer["agent"] for peer in peers if "agent" in peer)
        runs = ", ".join(peer["run"] for peer in peers if "run" in peer)
        serve = document.get("serve")
        return [
            Fact("Gate", "a2a gate"),
            Fact("Sandbox", sandboxes or "none"),
            Fact("Remote agents", agents or "none"),
            Fact("Run peers", runs or "none"),
            Fact("Serves", serve["name"] if serve else "nothing"),
            Fact("Max tasks", f"{document['max_tasks']} open at once"),
            Fact("Reaches the runner", "with its sandbox profile and agent entries"),
        ], (
            "A Run takes this policy, its sandbox profile and the pinned entries of its agents as "
            "they stand when it is created. A task beyond max tasks is refused until one ends."
        )
    return [], ""


def _expiry(secret: Row | None, now: int) -> str:
    if secret is None:
        return "not stored"
    if secret["expires_at"] is None:
        return "no expiry"
    if secret["expires_at"] <= now:
        return "expired"
    return f"expires in {format.coarse(secret['expires_at'] - now)}"


def _held(secret: Row | None, now: int) -> str:
    expiry = _expiry(secret, now)
    return f"mounted \u00b7 {expiry}" if secret and secret.get("mount") else expiry


def _state(secret: Row | None, now: int) -> str:
    expiry = _expiry(secret, now)
    return f"valid \u00b7 {expiry}" if secret and expiry != "expired" else expiry


def _pill(policy: Row) -> tuple[str, Tone]:
    if policy["profiles"] or policy["runs_open"]:
        return "IN USE", "green"
    return ("IDLE", "grey") if policy["runs_total"] else ("UNUSED", "grey")


def _serve(document: Row, names: dict[str, str]) -> list[Fact]:
    serve = document.get("serve")
    if not serve:
        return []
    return [
        Fact("Name", serve["name"]),
        Fact(
            "Accepts", ", ".join(names.get(caller) or short(caller) for caller in serve["accept"])
        ),
        Fact("Tasks at once", str(serve["max_tasks"])),
        Fact("Task timeout", f"{serve['task_timeout_seconds']} s"),
    ]


def policy_detail(
    policy: Row,
    secrets: dict[str, Row | None],
    now: int,
    networks: dict[str, Row] | None = None,
    names: dict[str, str] | None = None,
) -> PolicyDetail:
    networks = networks or {}
    document, kind = policy["document"], policy["kind"]
    tables: list[Table] = []
    if kind == "network":
        tables = _network_tables(document)
    elif kind == "mount":
        tables = _mount_tables(document)
    enforcement, enforcement_note = _enforcement(policy, networks)
    pill, pill_tone = _pill(policy)
    used, runs = _usage(policy)
    created = policy["created_at"]
    identity = [
        Fact("Id", short(policy["id"])),
        Fact("Kind", kind),
        Fact("Digest", _digest(policy["digest"], 8, 4)),
        Fact("Created", f"{_stamp(created)} \u00b7 {format.ago(created, now)}"),
        Fact("Status", "immutable"),
    ]
    notes = {
        "network": "The document as the API resolved and stored it. Its sha256 is the digest, "
        "and equivalent documents share one id.",
        "mount": "The document as the API resolved and stored it.",
        "shell": "Stored in a fixed order, so the same set always has one id.",
        "mcp": "",
        "model": "",
        "a2a": "Skills are stored in a fixed order, so the same grant always has one id.",
        "browser": "Limits are stored in bytes; the form asks for KiB.",
    }
    return PolicyDetail(
        id=policy["id"],
        name=policy_name(policy),
        named=bool(policy.get("name")),
        kind=kind,
        tag=TAGS[kind],
        tone="green" if _used(policy) else "faint",
        pill=pill,
        pill_tone=pill_tone,
        meta=[
            f"created {format.ago(policy['created_at'], now)}",
            _digest(policy["digest"], 20, 4),
            f"{used} \u00b7 {runs}" if policy["runs_total"] else used,
        ],
        tables=tables,
        workdir=document.get("workdir", ""),
        capabilities=_capabilities(policy),
        peer=_peer(document) if kind == "a2a" else "",
        serve=_serve(document, names or {}) if kind == "a2a" else [],
        browser=_browser(document, networks) if kind == "browser" else [],
        rules=mcp_rules(document) if kind == "mcp" else [],
        servers=_servers(policy) if kind == "mcp" else [],
        grants=grants(document, secrets, now) if kind == "mcp" else [],
        listing=kind == "mcp" and listing(document),
        providers=_providers(document) if kind == "model" else [],
        budget=_budget(document) if kind == "model" else [],
        starts=_starts(document) if kind == "model" else [],
        canonical=json.dumps(document, indent=2),
        canonical_note=notes[kind],
        identity=identity,
        enforcement=enforcement,
        enforcement_note=enforcement_note,
        secrets=[Fact(name, _held(secrets.get(name), now)) for name in secret_names(policy)],
    )


@dataclass(frozen=True)
class UsedRun:
    row: RunRow
    profile: str


@dataclass(frozen=True)
class UsedBy:
    profiles: list[ProfileRow]
    runs: list[UsedRun]
    opened: int
    finished: int


def used_by(policy: Row, profiles: list[Row], runs: list[Row], now: int) -> UsedBy:
    names: dict[str, str] = {profile["id"]: profile["name"] for profile in profiles}
    rows = run_rows(runs, [], now)
    return UsedBy(
        profiles=profile_rows(profiles, now),
        runs=[
            UsedRun(row, names.get(run["profile_id"] or "", str(run["profile_id"] or format.DASH)))
            for row, run in zip(rows, runs, strict=True)
        ],
        opened=policy["runs_open"],
        finished=policy["runs_total"] - policy["runs_open"],
    )


LISTS: dict[Kind, dict[str, tuple[str, ...]]] = {
    "mount": {"home": ("host_path", "guest_path", "mode")},
    "network": {
        "allow": ("protocol", "host", "ip"),
        "deny": ("protocol", "host", "ip"),
    },
    "shell": {},
    "a2a": {"agents": ("name", "agent"), "runs": ("name", "run")},
    "browser": {},
    "mcp": {
        "rules": ("effect", "server", "target", "arguments", "per_minute", "per_run"),
        "grants": ("name", "reads"),
    },
    "model": {
        "providers": (
            "name",
            "api",
            "url",
            "models",
            "credential",
            "timeout",
            "requests",
            "tools",
            "subscription",
        ),
    },
}
LIMITS = {
    "home": MAX_HOME,
    "allow": MAX_RULES,
    "deny": MAX_RULES,
    "rules": MAX_MCP_RULES,
    "grants": MAX_GRANTS,
    "providers": MAX_PROVIDERS,
    "agents": MAX_AGENT_PEERS,
    "runs": MAX_AGENT_PEERS,
}
BLANK: dict[str, dict[str, str]] = {
    "home": {"host_path": "", "guest_path": "", "mode": "ro"},
    "allow": {"protocol": "any", "host": "", "ip": ""},
    "deny": {"protocol": "any", "host": "", "ip": ""},
    "rules": {
        "effect": "allow",
        "server": "",
        "target": "",
        "arguments": "",
        "per_minute": "",
        "per_run": "",
    },
    "grants": {"name": "", "reads": ""},
    "agents": {"name": "", "agent": ""},
    "runs": {"name": "", "run": ""},
    "providers": {
        "name": "openai",
        "api": "openai",
        "url": DIALECT_URLS["openai"],
        "models": "",
        "credential": "openai-key",
        "timeout": "600",
        "requests": "60",
        "tools": "",
        "subscription": "",
    },
}
_ITEM = re.compile(r"^(\w+)\.(\d{1,4})\.(\w+)$", re.ASCII)


@dataclass(frozen=True)
class PolicyForm:
    kind: Kind = "mount"
    lists: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    workspace: str = ""
    workspace_mode: str = "rw"
    allow: tuple[str, ...] = ()
    max_input: str = ""
    max_output: str = ""
    name: str = ""
    listing: bool = False
    # The model each agent starts on; an agent left out keeps its own pick.
    start: dict[str, str] = field(default_factory=dict)
    # The mcp rules edited as JSON instead of row by row; None while the rows are shown.
    rules_json: str | None = None
    peer: str = "sandbox"
    sandbox: str = ""
    skills: tuple[str, ...] = tuple(SKILLS)
    max_tasks: str = MAX_TASKS
    browser: dict[str, str] = field(default_factory=lambda: dict(BROWSER_NEW))
    # What a Run holding the policy serves; no name serves nothing.
    serve_name: str = ""
    accept: tuple[str, ...] = ()
    serve_tasks: str = SERVE_TASKS
    serve_timeout: str = SERVE_TIMEOUT

    def items(self, name: str) -> list[dict[str, str]]:
        return self.lists.get(name, [])

    def full(self, name: str) -> bool:
        if self.kind == "a2a" and name in ("agents", "runs"):
            return len(self.items("agents")) + len(self.items("runs")) >= MAX_AGENT_PEERS
        return len(self.items(name)) >= LIMITS[name]

    def fields(self) -> list[tuple[str, str]]:
        pairs = [("kind", self.kind), ("workspace", self.workspace)]
        pairs += [("workspace_mode", self.workspace_mode)]
        pairs += [(f"cap.{name}", "on") for name in self.allow]
        pairs += [("max_input", self.max_input), ("max_output", self.max_output)]
        pairs += [("name", self.name)] + ([("list_names", "on")] if self.listing else [])
        pairs += [(f"start.{agent}", model) for agent, model in self.start.items()]
        if self.rules_json is not None:
            pairs += [("rules_json", self.rules_json)]
        if self.kind == "a2a":
            pairs += [("peer", self.peer), ("sandbox", self.sandbox)]
            pairs += [(f"skill.{name}", "on") for name in self.skills]
            pairs += [("max_tasks", self.max_tasks), ("serve_name", self.serve_name)]
            pairs += [(f"accept.{caller}", "on") for caller in self.accept]
            pairs += [("serve_tasks", self.serve_tasks), ("serve_timeout", self.serve_timeout)]
        if self.kind == "browser":
            pairs += list(self.browser.items())
        for name, items in self.lists.items():
            for index, item in enumerate(items):
                pairs += [(f"{name}.{index}.{key}", value) for key, value in item.items()]
        return pairs

    def rule_count(self) -> int:
        try:
            rules = json.loads(self.rules_json or "[]")
        except (ValueError, RecursionError):
            return 0
        return len(rules) if isinstance(rules, list) else 0

    def checked_name(self) -> str:
        return _named(self.name, POLICY_NAME, POLICY_NAME_RULE)

    def suggested(self, item: dict[str, str]) -> list[str]:
        taken = set(_split(item["models"]))
        return [model for model in MODEL_SUGGESTIONS.get(item["api"], ()) if model not in taken]

    def starts(self) -> list["StartChoice"]:
        served = [
            (model, item["api"])
            for item in self.items("providers")
            for model in _split(item["models"])
        ]
        choices = []
        for agent, title in HARNESSES.items():
            models = [model for model, api in served if api in APIS[agent]]
            empty = f"first model \u00b7 {models[0]}" if models else ""
            choices.append(
                StartChoice(
                    agent,
                    title,
                    self.start.get(agent, ""),
                    models,
                    empty or f"no {' or '.join(APIS[agent])} model here",
                )
            )
        return choices

    def stepped(self, step: str) -> "PolicyForm":
        if self.kind == "mcp" and step == "mode:json":
            rules = [
                _mcp_rule(item) for item in self.items("rules") if item["server"] or item["target"]
            ]
            return replace(self, rules_json=json.dumps(rules, indent=2))
        if self.kind == "mcp" and step == "mode:form":
            items = [_rule_item(rule) for rule in _json_rules(self.rules_json or "[]")]
            return replace(self, rules_json=None, lists={**self.lists, "rules": items})
        verb, _, rest = step.partition(":")
        name, _, tail = rest.partition(":")
        index, _, model = tail.partition(":")
        if name not in LISTS[self.kind]:
            return self
        items = list(self.items(name))
        if verb == "add" and not self.full(name):
            items.append(_blank(name, items))
        elif verb == "drop" and _index(index, items):
            del items[int(index)]
        elif verb == "dialect" and _index(index, items):
            items[int(index)] = _dialect_defaults(items[int(index)])
        elif verb == "model" and _index(index, items) and model:
            item = items[int(index)]
            models = _split(item["models"])
            if model not in models:
                items[int(index)] = item | {"models": ", ".join([*models, model])}
        return replace(self, lists={**self.lists, name: items})

    def _serve(self) -> Row:
        if not self.accept:
            raise FormError("pick the a2a policies whose Runs may hand it a task")
        return {
            "name": _named(self.serve_name, PEER_NAME, SERVE_RULE),
            "accept": list(self.accept),
            "max_tasks": _whole(self.serve_tasks, "tasks at once"),
            "task_timeout_seconds": _whole(self.serve_timeout, "task timeout"),
        }

    def document(self, images: list[Row] | None = None) -> Row:
        if self.kind == "browser":
            return _browser_document(self.browser, images or [])
        if self.kind == "mount":
            home = [item for item in self.items("home") if item["host_path"] or item["guest_path"]]
            return {
                "workspace": {"host_path": self.workspace, "mode": self.workspace_mode},
                "home": home,
            }
        if self.kind == "network":
            return {name: _rules(self.items(name)) for name in ("allow", "deny")}
        if self.kind == "shell":
            return {"allow": [name for name in CAPABILITIES if name in self.allow]}
        if self.kind == "a2a":
            peers: list[Row] = []
            if self.sandbox:
                peers.append(
                    {
                        "name": _named(self.peer, PEER_NAME, PEER_RULE),
                        "sandbox": self.sandbox,
                        "skills": [name for name in SKILLS if name in self.skills],
                    }
                )
            for item in self.items("agents"):
                if not item["agent"]:
                    raise FormError("pick the remote agent each peer names")
                peers.append(
                    {"name": _named(item["name"], PEER_NAME, PEER_RULE), "agent": item["agent"]}
                )
            for item in self.items("runs"):
                if not item["run"]:
                    raise FormError("name what each run peer serves")
                peers.append(
                    {
                        "name": _named(item["name"], PEER_NAME, PEER_RULE),
                        "run": _named(item["run"], PEER_NAME, SERVE_RULE),
                    }
                )
            a2a: Row = {"peers": peers, "max_tasks": _whole(self.max_tasks, "max tasks")}
            if self.serve_name:
                a2a["serve"] = self._serve()
            elif not peers:
                raise FormError("pick a sandbox profile, add a peer or serve the agent")
            return a2a
        if self.kind == "model":
            providers = [item for item in self.items("providers") if item["name"] or item["url"]]
            document: Row = {
                "providers": [_provider(item) for item in providers],
                "max_input_tokens": _whole(self.max_input, "max input tokens"),
                "max_output_tokens": _whole(self.max_output, "max output tokens"),
            }
            if self.start:
                document["start"] = dict(self.start)
            return document
        if self.rules_json is not None:
            rules = _json_rules(self.rules_json)
        else:
            items = [item for item in self.items("rules") if item["server"] or item["target"]]
            rules = [_mcp_rule(item) for item in items]
        rules += [_grant(item) for item in self.items("grants") if item["name"]]
        if self.listing:
            rules.append({"server": "secrets", "tool": "list", "effect": "allow"})
        return {"rules": rules}


# The a2a policies a serve may accept: a Run holding one of them may hand it a task.
def callers(policies: list[Row]) -> dict[str, str]:
    return {policy["id"]: policy.get("name") or short(policy["id"]) for policy in policies}


# Only a sandbox image boots as a browser VM; the api refuses any other.
def _browser_document(values: dict[str, str], images: list[Row]) -> Row:
    image = next((row for row in sandbox_images(images) if row["id"] == values["image"]), None)
    if image is None:
        raise FormError("pick a sandbox image")
    number = {name: _whole(values[name], label) for name, label in BROWSER_NUMBERS.items()}
    return {
        "image": {"id": image["id"], "digest": image["digest"]},
        "runtime": {name: number[name] for name in ("cpu", "memory_mib", "disk_gib")},
        "network": {"policy": values["network"] or None},
        "limits": {
            "call_timeout_seconds": number["call_timeout_seconds"],
            "snapshot_bytes": number["snapshot_kib"] * KIB,
            "screenshot_bytes": number["screenshot_kib"] * KIB,
        },
    }


def browser_images(form: PolicyForm, images: list[Row]) -> list[Option]:
    chosen = form.browser["image"]
    options = [
        Option(image["id"], f"{image['id']} \u00b7 v{image['version']}", image["id"] == chosen)
        for image in sandbox_images(images)
    ]
    if not any(option.selected for option in options):
        empty = "pick a sandbox image" if options else "no sandbox image registered"
        options.insert(0, Option("", empty, True))
    return options


def browser_networks(form: PolicyForm, policies: list[Row]) -> list[Option]:
    chosen = form.browser["network"]
    return [Option("", "none \u2014 reaches no host", chosen == "")] + [
        Option(policy["id"], policy_label(policy), policy["id"] == chosen)
        for policy in policies
        if policy["kind"] == "network"
    ]


def browser_from(document: Row) -> dict[str, str]:
    runtime, limits = document["runtime"], document["limits"]
    return {
        "image": document["image"]["id"],
        "network": document["network"]["policy"] or "",
        **{name: str(runtime[name]) for name in ("cpu", "memory_mib", "disk_gib")},
        "call_timeout_seconds": str(limits["call_timeout_seconds"]),
        "snapshot_kib": str(limits["snapshot_bytes"] // KIB),
        "screenshot_kib": str(limits["screenshot_bytes"] // KIB),
    }


@dataclass(frozen=True)
class StartChoice:
    agent: str
    title: str
    chosen: str
    models: list[str]
    empty: str


# A row left at any protocol with no host and no ip is an empty row, not a rule.
def _rules(items: list[dict[str, str]]) -> list[Row]:
    rules = []
    for item in items:
        rule = {key: value for key, value in item.items() if value not in ("", "any")}
        if rule:
            rules.append(rule)
    return rules


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _whole(value: str, label: str) -> int:
    value = value.strip()
    if not (value.isascii() and value.isdigit()) or len(value) > MAX_DIGITS:
        raise FormError(f"{label} must be a whole number")
    return int(value)


def _index(index: str, items: list[dict[str, str]]) -> bool:
    return (
        index.isascii() and index.isdigit() and len(index) <= MAX_DIGITS and int(index) < len(items)
    )


# A tool name never holds a colon, so a target with a scheme is a resource prefix.
def _mcp_rule(item: dict[str, str]) -> Row:
    rule: Row = {"server": item["server"], "effect": item["effect"]}
    rule["resource" if RESOURCE.match(item["target"]) else "tool"] = item["target"]
    if item["arguments"]:
        try:
            rule["arguments"] = json.loads(item["arguments"])
        except (ValueError, RecursionError):
            raise FormError("argument constraints must be a JSON object") from None
    for key, name in (("per_minute", "max_calls_per_minute"), ("per_run", "max_calls")):
        if item[key]:
            rule[name] = _whole(item[key], "a call budget")
    return rule


def _json_rules(text: str) -> list[Row]:
    try:
        rules = json.loads(text)
    except (ValueError, RecursionError):
        raise FormError("the rules must be valid JSON") from None
    if not isinstance(rules, list) or not all(isinstance(rule, dict) for rule in rules):
        raise FormError("the rules must be a JSON list of objects")
    if len(rules) > MAX_MCP_RULES:
        raise FormError(f"at most {MAX_MCP_RULES} rules")
    return rules


# The row a rule of the JSON fills; a field the rows cannot hold keeps the JSON open.
def _rule_item(rule: Row) -> dict[str, str]:
    known = {
        "server",
        "tool",
        "resource",
        "effect",
        "arguments",
        "max_calls_per_minute",
        "max_calls",
    }
    if set(rule) - known:
        raise FormError(f"a rule holds {sorted(set(rule) - known)[0]}, which the rows cannot show")
    budgets = {"per_minute": rule.get("max_calls_per_minute"), "per_run": rule.get("max_calls")}
    return {
        "effect": str(rule.get("effect", "allow")),
        "server": str(rule.get("server", "")),
        "target": str(rule.get("tool") or rule.get("resource") or ""),
        "arguments": json.dumps(rule["arguments"]) if rule.get("arguments") else "",
        **{key: "" if value is None else str(value) for key, value in budgets.items()},
    }


def _grant(item: dict[str, str]) -> Row:
    rule: Row = {
        "server": "secrets",
        "tool": "get",
        "effect": "allow",
        "arguments": {"name": {"equals": item["name"]}},
    }
    if item["reads"]:
        rule["max_calls"] = _whole(item["reads"], "a read budget")
    return rule


# A new provider starts at the first API the form does not hold yet, with its real URL.
def _blank(name: str, items: list[dict[str, str]]) -> dict[str, str]:
    blank = dict(BLANK[name])
    if name != "providers":
        return blank
    taken = {item["api"] for item in items}
    api = next((api for api in DIALECTS if api not in taken), DIALECTS[0])
    return _dialect_defaults({**blank, "api": api})


# Only a value still at another API's default follows the switch; a typed one stays.
def _dialect_defaults(item: dict[str, str]) -> dict[str, str]:
    api = item["api"]
    if api not in DIALECT_URLS:
        return item
    defaults = {
        "name": (set(DIALECT_URLS), api),
        "url": (set(DIALECT_URLS.values()), DIALECT_URLS[api]),
        "credential": ({f"{name}-key" for name in DIALECT_URLS}, f"{api}-key"),
    }
    changed = dict(item)
    for key, (known, value) in defaults.items():
        if item[key] in ("", *known):
            changed[key] = value
    return changed


def _named(value: str, pattern: re.Pattern[str], message: str) -> str:
    if not pattern.match(value):
        raise FormError(message)
    return value


def busy_note(policy: Row) -> str:
    parts = []
    if policy["profiles"]:
        parts.append(f"named by {_plural(len(policy['profiles']), 'profile')}")
    if policy["runs_open"]:
        parts.append(f"used by {_plural(policy['runs_open'], 'unfinished run')}")
    if not parts:
        return ""
    label = policy_name(policy)
    return f"{label} is {' and '.join(parts)}. It can be deleted once nothing uses it."


def check_credentials(document: Row, known: set[str]) -> None:
    for provider in document["providers"]:
        if provider["credential"] not in known:
            raise FormError(
                f"provider {provider['name']} names {provider['credential']}, which is not a "
                "secret: pick one from the list"
            )


def _provider(item: dict[str, str]) -> Row:
    tools = _split(item["tools"])
    return (
        {
            "name": _named(item["name"], PROVIDER_NAME, PROVIDER_RULE),
            "api": item["api"],
            "url": item["url"],
            "credential": _named(item["credential"], SECRET_NAME, CREDENTIAL_RULE),
            "models": _split(item["models"]),
            "timeout_seconds": _whole(item["timeout"], "timeout"),
            "max_requests_per_minute": _whole(item["requests"], "requests per minute"),
        }
        | ({"provider_tools": tools} if tools else {})
        | ({"subscription": True} if item["subscription"] == "yes" else {})
    )


# The first of <kind>_alpha, <kind>_beta... no policy of that kind holds yet.
def default_name(form: PolicyForm, policies: list[Row]) -> PolicyForm:
    taken = {policy.get("name") for policy in policies if policy["kind"] == form.kind}
    numbers = (str(number) for number in range(len(GREEK) + 1, len(GREEK) + len(taken) + 2))
    names = (f"{form.kind}_{suffix}" for suffix in (*GREEK, *numbers))
    return replace(form, name=next(name for name in names if name not in taken))


def new_form(kind: str) -> PolicyForm:
    chosen = KIND_OF.get(kind, "mount")
    starts = {"network": ["allow"], "mcp": ["rules"], "model": ["providers"]}.get(chosen, [])
    form = PolicyForm(chosen, {name: [dict(BLANK[name])] for name in starts})
    return replace(form, max_input=MAX_INPUT, max_output=MAX_OUTPUT) if chosen == "model" else form


def read_form(fields: dict[str, str]) -> PolicyForm:
    kind = KIND_OF.get(fields.get("kind", ""), "mount")
    found: dict[str, dict[int, dict[str, str]]] = {}
    for key, value in fields.items():
        match = _ITEM.match(key)
        if match and match[1] in LISTS[kind] and match[3] in LISTS[kind][match[1]]:
            found.setdefault(match[1], {}).setdefault(int(match[2]), {})[match[3]] = value.strip()
    lists = {
        name: [
            {key: found.get(name, {})[index].get(key, BLANK[name][key]) for key in keys}
            for index in sorted(found.get(name, {}))
        ]
        for name, keys in LISTS[kind].items()
    }
    lists = {name: items[: LIMITS.get(name, MAX_MCP_RULES)] for name, items in lists.items()}
    return PolicyForm(
        kind,
        lists,
        fields.get("workspace", "").strip(),
        fields.get("workspace_mode", "rw") if fields.get("workspace_mode") in MODES else "rw",
        tuple(name for name in CAPABILITIES if fields.get(f"cap.{name}")),
        fields.get("max_input", "").strip(),
        fields.get("max_output", "").strip(),
        fields.get("name", "").strip(),
        bool(fields.get("list_names")),
        {
            agent: fields[f"start.{agent}"].strip()
            for agent in HARNESSES
            if kind == "model" and fields.get(f"start.{agent}", "").strip()
        },
        fields.get("rules_json") if kind == "mcp" else None,
        fields.get("peer", "sandbox").strip(),
        fields.get("sandbox", "").strip(),
        tuple(name for name in SKILLS if fields.get(f"skill.{name}")),
        fields.get("max_tasks", MAX_TASKS).strip(),
        {name: fields.get(name, value).strip() for name, value in BROWSER_NEW.items()},
        serve_name=fields.get("serve_name", "").strip() if kind == "a2a" else "",
        accept=tuple(
            key.removeprefix("accept.")
            for key, value in fields.items()
            if key.startswith("accept.") and value and kind == "a2a"
        )[:MAX_CALLERS],
        serve_tasks=fields.get("serve_tasks", SERVE_TASKS).strip(),
        serve_timeout=fields.get("serve_timeout", SERVE_TIMEOUT).strip(),
    )


# A mount document maps back as its first mount to the workspace and the rest to home.
def from_document(policy: Row) -> PolicyForm:
    document, kind = policy["document"], policy["kind"]
    if kind == "mount":
        workspace, *home = document["mounts"]
        items = [
            {
                "host_path": mount["host_path"],
                "guest_path": mount["guest_path"].removeprefix(GUEST_HOME),
                "mode": mount["mode"],
            }
            for mount in home
        ]
        return PolicyForm("mount", {"home": items}, workspace["host_path"], workspace["mode"])
    if kind == "network":
        return PolicyForm(
            "network",
            {
                name: [
                    {
                        "protocol": rule["protocol"] or "any",
                        "host": rule["host"] or "",
                        "ip": rule["ip"] or "",
                    }
                    for rule in document[name]
                ]
                for name in ("allow", "deny")
            },
        )
    if kind == "shell":
        return PolicyForm("shell", allow=tuple(document["allow"]))
    if kind == "a2a":
        sandbox = next((peer for peer in document["peers"] if "sandbox" in peer), None)
        agents = [
            {"name": peer["name"], "agent": peer["agent"]}
            for peer in document["peers"]
            if "agent" in peer
        ]
        runs = [
            {"name": peer["name"], "run": peer["run"]}
            for peer in document["peers"]
            if "run" in peer
        ]
        serve = document.get("serve") or {}
        return PolicyForm(
            "a2a",
            {"agents": agents, "runs": runs},
            peer=sandbox["name"] if sandbox else "sandbox",
            sandbox=sandbox["sandbox"] if sandbox else "",
            skills=tuple(sandbox["skills"]) if sandbox else tuple(SKILLS),
            max_tasks=str(document["max_tasks"]),
            serve_name=serve.get("name", ""),
            accept=tuple(serve.get("accept", ())),
            serve_tasks=str(serve.get("max_tasks", SERVE_TASKS)),
            serve_timeout=str(serve.get("task_timeout_seconds", SERVE_TIMEOUT)),
        )
    if kind == "browser":
        return PolicyForm("browser", browser=browser_from(document))
    if kind == "model":
        return PolicyForm(
            "model",
            {
                "providers": [
                    {
                        "name": provider["name"],
                        "api": provider["api"],
                        "url": provider["url"],
                        "models": ", ".join(provider["models"]),
                        "credential": provider["credential"],
                        "timeout": str(provider["timeout_seconds"]),
                        "requests": str(provider["max_requests_per_minute"]),
                        "tools": ", ".join(provider.get("provider_tools", [])),
                        "subscription": "yes" if provider.get("subscription") else "",
                    }
                    for provider in document["providers"]
                ]
            },
            max_input=str(document["max_input_tokens"]),
            max_output=str(document["max_output_tokens"]),
            start=dict(document.get("start", {})),
        )
    grants = _grants(document)
    told = [rule for rule in document["rules"] if rule not in grants and not _lists(rule)]
    return PolicyForm(
        "mcp",
        {
            "rules": [
                {
                    "effect": rule["effect"],
                    "server": rule["server"],
                    "target": rule.get("tool") or rule.get("resource", ""),
                    "arguments": json.dumps(rule["arguments"]) if rule.get("arguments") else "",
                    "per_minute": str(rule.get("max_calls_per_minute") or ""),
                    "per_run": str(rule.get("max_calls") or ""),
                }
                for rule in told
            ],
            "grants": [
                {
                    "name": rule["arguments"]["name"]["equals"],
                    "reads": str(rule.get("max_calls") or ""),
                }
                for rule in grants
            ],
        },
        name=policy.get("name") or "",
        listing=listing(document),
    )
