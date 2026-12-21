from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote

Tone = Literal["blue", "green", "amber", "red", "grey", "faint", "violet"]


@dataclass(frozen=True)
class Tile:
    key: str
    label: str
    tone: Tone
    qualifier: str = ""


@dataclass(frozen=True)
class Action:
    label: str
    href: str
    overlay: bool = False
    feature: str | None = None


@dataclass(frozen=True)
class Chip:
    label: str
    tone: Tone = "grey"


@dataclass(frozen=True)
class ListPage:
    key: str
    title: str
    href: str
    tiles: tuple[Tile, ...] = ()
    action: Action | None = None
    chip: Chip | None = None
    header: bool = True
    heading: str = ""
    feature: str | None = None
    section: str = ""
    link: Action | None = None


NAV: tuple[ListPage, ...] = (
    ListPage(
        key="runs",
        title="Runs",
        href="/runs",
        tiles=(
            Tile("active", "Active runs", "blue"),
            Tile("queued", "Queued", "grey"),
            Tile("waiting_merge", "Waiting merge", "amber"),
            Tile("failed", "Failed", "red", qualifier="24h"),
        ),
        header=False,
    ),
    ListPage(
        key="runners",
        title="Runners",
        href="/runners",
        tiles=(
            Tile("live", "Live", "green"),
            Tile("stale", "Stale", "amber"),
            Tile("revoked", "Revoked", "red"),
            Tile("slots_busy", "Slots busy", "blue"),
        ),
        action=Action("Enroll runner", "/runners/enroll", feature="runners.manage"),
        chip=Chip("enrollment open", "green"),
    ),
    ListPage(
        key="images",
        title="Images",
        href="/images",
        tiles=(
            Tile("registered", "Registered", "blue"),
            Tile("in_use", "In use", "green"),
            Tile("unused", "Unused", "faint"),
            Tile("catalog_size", "Catalog size", "grey"),
        ),
        action=Action("Register image", "/images/register", overlay=True, feature="images.write"),
        chip=Chip("rows are immutable", "grey"),
    ),
    ListPage(
        key="profiles",
        title="Profiles",
        href="/profiles",
        tiles=(
            Tile("profiles", "Profiles", "blue"),
            Tile("policies", "Policies", "green"),
            Tile("secrets", "Secrets", "amber"),
            Tile("runs_24h", "Runs 24h", "grey"),
        ),
        action=Action("New profile", "/profiles/new", overlay=True, feature="profiles.write"),
        chip=Chip("a Run copies, never references", "grey"),
    ),
    ListPage(
        key="sandboxes",
        title="Sandboxes",
        href="/sandboxes",
        tiles=(
            Tile("profiles", "Sandbox profiles", "blue"),
            Tile("ready", "Branches ready", "green"),
            Tile("failed", "Failed builds", "amber"),
            Tile("cache", "Cache size", "grey"),
        ),
        action=Action(
            "New sandbox profile", "/sandboxes/new", overlay=True, feature="profiles.write"
        ),
        chip=Chip("branches stay cached on their runner", "blue"),
    ),
    ListPage(
        key="policies",
        title="Policies",
        href="/policies",
        tiles=(
            Tile("mount", "Mount", "blue"),
            Tile("network", "Network", "green"),
            Tile("shell", "Shell", "amber"),
            Tile("mcp", "MCP", "grey"),
            Tile("model", "Model", "violet"),
            Tile("a2a", "A2A", "blue"),
            Tile("browser", "Browser", "green"),
        ),
        action=Action("New policy", "/policies/new", overlay=True, feature="policies.write"),
        chip=Chip("immutable \u00b7 a new document is a new id", "blue"),
    ),
    ListPage(
        key="mcp",
        title="MCP",
        href="/mcp",
        tiles=(
            Tile("servers", "Servers", "blue"),
            Tile("enabled", "Enabled", "green"),
            Tile("named", "Named by policies", "amber"),
            Tile("held", "Held by Runs", "grey"),
        ),
        action=Action("Register server", "/mcp/_new", overlay=True, feature="mcp_servers.write"),
        chip=Chip("credentials by name only", "blue"),
        heading="MCP servers",
    ),
    ListPage(
        key="a2a",
        title="A2A",
        href="/a2a",
        tiles=(
            Tile("agents", "Agents", "blue"),
            Tile("enabled", "Enabled", "green"),
            Tile("named", "Named by policies", "amber"),
            Tile("held", "Held by Runs", "grey"),
        ),
        action=Action("Register agent", "/a2a/_new", overlay=True, feature="a2a_agents.write"),
        chip=Chip("cards pinned by digest", "blue"),
        heading="A2A agents",
    ),
    ListPage(
        key="secrets",
        title="Secrets",
        href="/secrets",
        tiles=(
            Tile("secrets", "Secrets", "blue"),
            Tile("in_use", "In use", "green"),
            Tile("expiring", "Expiring", "amber"),
            Tile("held", "Held by Runs", "grey"),
        ),
        action=Action("New secret", "/secrets/_new", overlay=True, feature="secrets.write"),
        chip=Chip("values are never shown", "blue"),
    ),
    ListPage(
        key="audit",
        title="Audit",
        href="/audit",
        tiles=(
            Tile("events_24h", "Events 24h", "blue"),
            Tile("gate_denials", "Gate denials", "red"),
            Tile("refused", "Refused", "green"),
            Tile("spool_lag", "Spool lag", "amber"),
        ),
        action=Action("Export", "/audit/export"),
        chip=Chip("live tail", "green"),
    ),
    ListPage(
        key="users",
        title="Users",
        href="/users",
        tiles=(
            Tile("users", "Users", "blue"),
            Tile("admins", "Admins", "green"),
            Tile("must_change", "Must change", "amber"),
            Tile("groups", "Groups", "grey"),
        ),
        action=Action("New user", "/users/_new", overlay=True),
        chip=Chip("passwords are never shown", "blue"),
        feature="users.manage",
        link=Action("Groups", "/groups"),
    ),
)
GROUPS = ListPage(
    key="groups",
    title="Groups",
    href="/groups",
    tiles=(
        Tile("groups", "Groups", "blue"),
        Tile("members", "Members", "green"),
        Tile("features", "Features", "amber"),
        Tile("alone", "Without a group", "grey"),
    ),
    action=Action("New group", "/groups/_new", overlay=True),
    chip=Chip("reading needs no feature", "blue"),
    feature="users.manage",
    section="users",
    link=Action("Users", "/users"),
)

PAGES: dict[str, ListPage] = {page.key: page for page in (*NAV, GROUPS)}


@dataclass
class TileValue:
    number: str = ""
    note: str = ""


@dataclass
class Summary:
    subtitle: str = ""
    values: dict[str, TileValue] = field(default_factory=dict)


@dataclass(frozen=True)
class Filter:
    key: str
    label: str

    @property
    def href(self) -> str:
        return "/runs" if self.key == "all" else f"/runs?state={self.key}"


RUN_FILTERS: tuple[Filter, ...] = (
    Filter("all", "All"),
    Filter("active", "Active"),
    Filter("queued", "Queued"),
    Filter("waiting_merge", "Waiting merge"),
    Filter("failed", "Failed"),
)

STATUS_TONE: dict[str, Tone] = {
    "PENDING": "grey",
    "STARTING": "blue",
    "STARTED": "blue",
    "SUSPENDED": "violet",
    "STOPPING": "blue",
    "COLLECTING": "blue",
    "WAITING_MERGE": "amber",
    "COMPLETED": "green",
    "FAILED": "red",
    "CANCELLED": "grey",
}

RUNNER_TONE: dict[str, Tone] = {"live": "green", "stale": "amber", "revoked": "red"}


@dataclass(frozen=True)
class SearchFilter:
    key: str
    label: str
    path: str
    param: str = "state"

    def href(self, query: str) -> str:
        params = [] if self.key == "all" else [f"{self.param}={self.key}"]
        params += [f"q={quote(query)}"] if query else []
        return self.path + ("?" + "&".join(params) if params else "")


RUNNER_FILTERS: tuple[SearchFilter, ...] = (
    SearchFilter("all", "All", "/runners"),
    SearchFilter("live", "Live", "/runners"),
    SearchFilter("stale", "Stale", "/runners"),
    SearchFilter("revoked", "Revoked", "/runners"),
)
RUNNER_COLUMNS = ("RUNNER", "SLOTS", "LEASE", "HEARTBEAT", "ROTATES IN", "")
RUNNER_NOTE = (
    "Tokens are never shown here \u2014 the API keeps only their SHA-256, "
    "and a heartbeat past half the lifetime returns a replacement."
)
LEASE_NOTE = "renewed on every heartbeat \u00b7 expiry fences the runner's VMs"

IMAGE_FILTERS: tuple[SearchFilter, ...] = (
    SearchFilter("all", "All", "/images"),
    SearchFilter("in_use", "In use", "/images"),
    SearchFilter("unused", "Unused", "/images"),
)
IMAGE_COLUMNS = ("IMAGE", "VERSION", "DIGEST", "SOURCE", "REGISTERED", "USAGE")
IMAGE_NOTE = (
    "An image row is never rewritten \u2014 a new build is a new version, "
    "and a Run pins the digest it booted."
)
SOURCE_NOTE = (
    "The runner downloads the file itself and trusts this digest, not the host that served "
    "it. https only, no credentials, and the API never contacts the url."
)

PROFILE_FILTERS: tuple[SearchFilter, ...] = (
    SearchFilter("all", "All", "/profiles"),
    SearchFilter("used", "Used", "/profiles"),
    SearchFilter("unused", "Unused", "/profiles"),
)
PROFILE_COLUMNS = ("PROFILE", "RUNTIME", "POLICIES", "MERGE", "TIMEOUT", "RUNS", "")
PROFILE_NOTE = (
    "A profile is only a starting point: creating a Run copies these values into a spec "
    "that never changes again, so editing a profile leaves every started Run alone."
)
POLICY_FILTERS: tuple[SearchFilter, ...] = (
    SearchFilter("all", "All", "/policies", "kind"),
    SearchFilter("mount", "Mount", "/policies", "kind"),
    SearchFilter("network", "Network", "/policies", "kind"),
    SearchFilter("shell", "Shell", "/policies", "kind"),
    SearchFilter("mcp", "MCP", "/policies", "kind"),
    SearchFilter("model", "Model", "/policies", "kind"),
    SearchFilter("a2a", "A2A", "/policies", "kind"),
    SearchFilter("browser", "Browser", "/policies", "kind"),
)
POLICY_COLUMNS = ("POLICY", "KIND", "DOCUMENT", "USED BY", "CREATED", "")
POLICY_NOTE = (
    "A policy never changes: the API stores the resolved document once, an equivalent "
    "document returns the same id, and a Run keeps a snapshot of what it started with."
)
SECRET_FILTERS: tuple[SearchFilter, ...] = (
    SearchFilter("all", "All", "/secrets"),
    SearchFilter("valid", "Valid", "/secrets"),
    SearchFilter("expiring", "Expiring", "/secrets"),
    SearchFilter("expired", "Expired", "/secrets"),
    SearchFilter("used", "Used", "/secrets"),
    SearchFilter("unused", "Unused", "/secrets"),
)
SERVER_FILTERS: tuple[SearchFilter, ...] = (
    SearchFilter("all", "All", "/mcp"),
    SearchFilter("external", "External", "/mcp"),
    SearchFilter("built-in", "Built-in", "/mcp"),
    SearchFilter("disabled", "Disabled", "/mcp"),
    SearchFilter("unused", "Unused", "/mcp"),
)
SERVER_COLUMNS = ("SERVER", "KIND", "URL", "CREDENTIAL", "LIMITS", "POLICIES", "RUNS", "")
SERVERS_NOTE = (
    "A policy names a server by its name. A Run copies the entry when it is created, so a later "
    "edit reaches new Runs only. Disable takes the server out of every Run that has not started."
)
REGISTER_NOTE = (
    "An external server joins the catalog once. Policies name it, and each Run copies the entry "
    "it starts with."
)
EDIT_NOTE = "Only what changed is sent. A Run keeps the entry it was created with."
CREDENTIAL_NOTE = (
    "The credential is naos's access to the server. The broker sends it as a Bearer header from "
    "the host; an agent never lists or receives it. A secret an agent may read is granted in an "
    "mcp policy instead."
)
ENTRY_NOTE = (
    "The credential is naos's own access to this server. The broker adds it as a Bearer header on "
    "the host; no agent lists or receives it, and its value is never shown here."
)
NAMING_NOTE = (
    "The mcp policies with a rule that names {name}. A policy cannot name a server the catalog "
    "does not hold."
)
HOLDING_NOTE = (
    "A Run holds the entry it was created with. Edit reaches new Runs only. Disable also takes "
    "{name} out of a Run that has not started, and never out of one that has."
)
CALLS_NOTE = "Counted from the mcp_call events of the runners. Arguments are never logged."
DISABLE_NOTE = (
    "The rules stay as they are, so a call to {name} from a pending Run is denied on the host. "
    "Enable brings the server back for Runs created afterwards."
)
AGENT_FILTERS: tuple[SearchFilter, ...] = (
    SearchFilter("all", "All", "/a2a"),
    SearchFilter("pinned", "Pinned", "/a2a"),
    SearchFilter("not-pinned", "Not pinned", "/a2a"),
    SearchFilter("disabled", "Disabled", "/a2a"),
    SearchFilter("unused", "Unused", "/a2a"),
)
AGENT_COLUMNS = ("AGENT", "CARD", "CARD URL", "CREDENTIAL", "LIMITS", "POLICIES", "RUNS", "")
AGENTS_NOTE = (
    "A policy names an agent by its name. A Run copies the entry and its pinned digest when it "
    "is created; the runner refuses calls once the card no longer matches. Disable takes the "
    "agent out of every Run that has not started."
)
AGENT_REGISTER_NOTE = (
    "A remote agent joins the registry once. An operator pins its card, policies name it, and "
    "each Run copies the entry it starts with."
)
AGENT_EDIT_NOTE = (
    "Only what changed is sent. A new card url drops the pinned card, so read and pin it again."
)
AGENT_CREDENTIAL_NOTE = (
    "The credential is naos's access to the agent. The runner sends it from the host in the "
    "header chosen above; an agent in a Run never lists or receives it."
)
AGENT_ENTRY_NOTE = (
    "The credential is naos's own access to this agent. The runner sends it from the host; no "
    "agent in a Run reads it, and its value is never shown here."
)
AGENT_NAMING_NOTE = (
    "The a2a policies with a peer on {name}. A policy cannot name an agent the registry does "
    "not hold."
)
AGENT_HOLDING_NOTE = (
    "A Run holds the entry and digest it was created with. Edit and pin reach new Runs only. "
    "Disable takes {name} out of a Run that has not started, and never out of one that has."
)
CARD_NOTE = (
    "Read through a runner's gate, as the card a Run checks before each call. What the card "
    "says reaches agents as untrusted data. naos keeps only the pinned digest, so check the card "
    "below before you pin it."
)
AGENT_DISABLE_NOTE = (
    "The policies stay as they are, so a2a__send to {name} from a pending Run is refused on the "
    "host. Enable brings the agent back for Runs created afterwards."
)
SECRET_COLUMNS = ("SECRET", "STATE", "EXPIRES", "USED BY", "ROTATED", "HELD BY", "")
TYPED_ONCE_NOTE = (
    "A value is typed once and never shown again. Rotate keeps the name; the next issue to a "
    "runner carries the new value. Delete is refused while a server, a policy or an open Run "
    "names the secret."
)
WRITE_ONLY_NOTE = (
    "The value is write-only: typed once, sent to the API and never shown again \u2014 not "
    "here, not in a log, not in the audit. Rotate replaces it and keeps the name."
)
NAMED_NOTE = (
    "A credential is put in place by naos and never listed to agents. A row opens its policy."
)
HELD_NOTE = (
    "A Run holds the value from issue until it leaves STARTED. Delete is refused meanwhile; "
    "every Run it was ever issued to is in Used by."
)
ISSUED_NOTE = (
    "A Run is listed once the secret was issued to it. It holds the value until it leaves "
    "STARTED; a finished Run stays listed."
)
SENT_ONCE_NOTE = (
    "The value is sent once and never shown again: not in this form, a redirect, an error or a log."
)
ROTATE_NOTE = (
    "The name stays. The next issue to a runner carries the new value; a Run already holding "
    "the old one keeps it until its credential TTL ends."
)
EXPIRY_NOTE = "Changes expires_at only. The value is not touched and nothing is sent to a runner."
MOUNT_NOTE = "Changes the path only. The value is not touched and no access is granted."
NEVER_NOTE = (
    "The secret stays valid until someone rotates it, sets a term or deletes it. A Run still "
    "gets it only for the credential TTL. No keeps the previous choice."
)
ERASED_NOTE = (
    "The value is erased from the API and cannot be brought back. Its audit events stay; "
    "none of them ever carried the value."
)
IDENTITY_NOTE = (
    "A policy is never edited: a different document is a new policy with its own id. One that "
    "no profile names and no run took can be deleted."
)
SECRETS_NOTE = "Names only. Credentials are issued to the runner per Run and never shown here."
BUDGET_NOTE = (
    "Each Run spends its own budget. A call is refused once either side is spent; calls in "
    "flight may overshoot it."
)
USED_NOTE = (
    "A Run keeps the snapshot it started with, so it stays listed here even after its "
    "profile moves to another policy."
)
POLICY_FORM_NOTE = (
    "A policy never changes once created. The same document returns the policy that "
    "already holds it."
)
POLICY_FORM_HINTS = {
    "mount": "A host path is absolute, normalized and inside one of the roots the API allows; "
    "anything else is refused with 422.",
    "network": "A rule sets at least one of protocol, host or ip. Hosts are lowercased and lose "
    "a trailing dot; an address goes in ip, never in host; localhost is refused.",
    "shell": "At least one capability. The gate serves only the paths the Run's mount policy "
    "names, whatever this list grants.",
    "mcp": "Deny wins over allow, and what no rule names is denied. A tool ending in * names "
    "every tool that starts with it. A server is picked from the MCP catalog; a rule that can "
    "never match is refused.",
    "model": "Credential is the name of a secret, never its value. A model belongs to one "
    "provider. The budget is for one whole Run.",
    "a2a": "At most one sandbox and 8 remote agents and run peers. What a peer answers reaches "
    "the agent as untrusted data. The MCP policy still decides which a2a tools the agent may call.",
    "browser": "The browser VM runs Chromium and its MCP server only, nothing the agent can exec, "
    "and nothing in it outlives the Run. Every page reaches the agent as untrusted data; the MCP "
    "policy still decides which browser tools it may call.",
}
PLAIN_NOTE = (
    "The credential and every call travel unencrypted. {address} is off loopback: the runner "
    "reaches it only while NAOS_AGENT_ALLOWED_UNSECURED_CONNECTIONS lists it, and refuses the "
    "call otherwise."
)
ACCESS_HINT = (
    "api key or subscription. A subscription signs Claude Code in with its own token: only "
    "api.anthropic.com, one provider per policy."
)
SUBSCRIPTION_HINT = (
    "The credential is the token of claude setup-token, a secret with Mount: only mounted secrets "
    "are offered here. Claude Code reads it from that file in a Run on the claude harness; naos "
    "never shows its value."
)
START_HINT = (
    "optional \u00b7 the model each agent starts on in a Run \u00b7 a list holds only models of "
    "the apis the agent speaks \u00b7 without a pick, the agent starts on the first of them"
)
START_NOTE = (
    "The model each agent starts on, and the provider that serves it. The other agents start "
    "on the first model of an api they speak. A Run checks the one of its agent again when it "
    "is created."
)
WORKSPACE_HINT = (
    "Mounted at /naos/<last segment of the host path> and used as the workdir. rw writes land "
    "on the upper disk and reach the host only through a merge."
)
EXISTS_NOTE = (
    "This document resolves to a policy the API already holds, so nothing new was created. "
    "Equivalent documents share one digest and one id; pick that id in a profile."
)
COPY_NOTE = (
    "Creating a Run copies these values into its own spec, which never changes again "
    "\u2014 an edit here never reaches a Run that has started."
)
POLICIES_NOTE = (
    "Documents as the API resolved them. A secret appears by name only; "
    "its value never leaves the API."
)
OPEN_NOTE = (
    "Edit is refused while a run from this profile is open. "
    "Every run ever launched from it is in Runs."
)
FORM_NOTE = (
    "A Run copies these values when it is created. An edit later never reaches a Run "
    "that has started."
)
GATES_NOTE = (
    "Every gate starts closed: none allows nothing until you pick a policy. "
    "An MCP or a model policy names its secrets; their values never reach this form. "
    "An A2A policy names the sandbox profile a Run may start; a browser policy, the browser VM "
    "it may boot."
)
SANDBOX_FILTERS: tuple[SearchFilter, ...] = (
    SearchFilter("all", "All", "/sandboxes"),
    SearchFilter("used", "Used", "/sandboxes"),
    SearchFilter("unused", "Unused", "/sandboxes"),
)
SANDBOX_COLUMNS = ("PROFILE", "IMAGE", "RECIPE", "NETWORK", "RUNTIME", "BRANCHES", "")
SANDBOX_NOTE = (
    "A branch is the sandbox image after its recipe ran as root. The runner keeps it in its "
    "cache, so the next Run with the same image, recipe and build network starts at once."
)
BRANCH_FILTERS: tuple[SearchFilter, ...] = (
    SearchFilter("all", "All", "/sandboxes", "branches"),
    SearchFilter("ready", "Ready", "/sandboxes", "branches"),
    SearchFilter("building", "Building", "/sandboxes", "branches"),
    SearchFilter("failed", "Failed", "/sandboxes", "branches"),
)
BRANCH_COLUMNS = (
    "BRANCH",
    "RUNNER",
    "IMAGE \u00b7 RECIPE",
    "STATUS",
    "SIZE",
    "BUILT \u00b7 USED",
    "",
)
BRANCH_NOTE = (
    "Runners report their branches. Deleting one tells its runner to drop it from the cache; "
    "a Run that holds it keeps its copy, and the next Run builds it again."
)
SANDBOX_FORM_NOTE = (
    "A Run takes these values when it starts its sandbox. A changed image, recipe or build "
    "network makes a new branch; the old one stays until deleted."
)
SANDBOX_NETWORK_NOTE = (
    "The build network is what the recipe reaches while a branch is prepared; the run network "
    "is what the sandbox reaches during a Run, through the runner's proxy. None allows nothing."
)
SANDBOX_COPY_NOTE = (
    "A Run takes these values when its sandbox starts. A changed image, recipe, build network "
    "or disk makes a new branch."
)
RECIPE_NOTE = (
    "Runs as root on a copy of the image while a branch is built. Its log tail stays with "
    "the branch. Editing the recipe builds a new branch; the old one stays until deleted."
)
NAMED_BY_NOTE = (
    "A Run whose profile names one of these policies may start this sandbox. Delete is "
    "refused while a policy names it."
)
BRANCHES_NOTE = (
    "Each runner builds its own branch the first time a Run needs it. Delete a branch from "
    "the Sandboxes list."
)


@dataclass(frozen=True)
class RowAction:
    label: str
    href: str
    post: bool = False
    confirm: str = ""
    overlay: bool = False


# Cancel is the one action that changes a Run, so it asks first; the api authorizes it either way.
ROW_ACTIONS: dict[str, RowAction] = {
    "PENDING": RowAction("Cancel", "/runs/{id}/cancel", post=True, confirm="Cancel run #{seq}?"),
    "WAITING_MERGE": RowAction("Review", "/runs/{id}/changes", overlay=True),
    "COMPLETED": RowAction("Diff", "/runs/{id}/changes", overlay=True),
    "FAILED": RowAction("Logs", "/runs/{id}/logs"),
}
OPEN_ACTION = RowAction("Open", "/runs/{id}", overlay=True)

RUN_COLUMNS = ("RUN", "STATUS", "SPEC", "RUNNER", "STARTED", "DURATION", "")

# The lifecycle of AGENTS.md, which the api enforces and this footer only states.
LIFECYCLE: tuple[str, ...] = (
    "PENDING",
    "STARTING",
    "STARTED",
    "STOPPING",
    "COLLECTING",
    "WAITING_MERGE",
    "COMPLETED",
)
EXITS: tuple[tuple[str, str], ...] = (
    ("any state before COMPLETED", "FAILED"),
    ("PENDING", "CANCELLED"),
)
FENCING = "an expired lease fences its runs"

FINISHED = frozenset({"COMPLETED", "FAILED", "CANCELLED"})


def shown_status(run: dict[str, Any]) -> str:
    """A suspended Run is STARTED to the api, with its VM paused; screens name it apart."""
    return "SUSPENDED" if run.get("suspended_at") else str(run["status"])


# The states POST /runs/{id}/stop moves; the api answers the rest with the Run unchanged.
STOPPABLE = frozenset({"PENDING", "STARTING", "STARTED"})
MERGE_MEANING: dict[str, str] = {
    "ask": "manual approval",
    "always": "automatic unless sensitive",
    "never": "workspace untouched",
}
