from dataclasses import dataclass
from typing import Literal

from naos_web import format
from naos_web.client import Row
from naos_web.pages import SearchFilter, Summary, TileValue, Tone

UserState = Literal["all", "active", "admins", "must_change", "disabled", "no_group"]
GroupState = Literal["all", "builtin", "members", "empty", "runs", "admin"]

USER_FILTERS: tuple[SearchFilter, ...] = (
    SearchFilter("all", "All", "/users"),
    SearchFilter("active", "Active", "/users"),
    SearchFilter("admins", "Admins", "/users"),
    SearchFilter("must_change", "Must change", "/users"),
    SearchFilter("disabled", "Disabled", "/users"),
    SearchFilter("no_group", "No group", "/users"),
)
GROUP_FILTERS: tuple[SearchFilter, ...] = (
    SearchFilter("all", "All", "/groups"),
    SearchFilter("builtin", "Builtin", "/groups"),
    SearchFilter("members", "With members", "/groups"),
    SearchFilter("empty", "Empty", "/groups"),
    SearchFilter("runs", "Runs", "/groups"),
    SearchFilter("admin", "Admin features", "/groups"),
)
USER_COLUMNS = ("USER", "STATE", "GROUPS", "FEATURES", "PASSWORD", "CREATED", "")
GROUP_COLUMNS = ("GROUP", "KIND", "MEMBERS", "FEATURES", "CREATED", "")

FEATURES: dict[str, str] = {
    "runs.start": "start a Run, from a profile or by hand",
    "runs.operate": "stop, delete, attach to and re-police a Run",
    "runs.merge": "merge or reject what a Run changed",
    "profiles.write": "create, change and delete profiles",
    "policies.write": "create, change and delete policies",
    "images.write": "register and delete images",
    "secrets.write": "create, rotate and delete secrets",
    "mcp_servers.write": "register, change, disable and enable MCP servers",
    "a2a_agents.write": "register, change, disable, enable and pin remote A2A agents",
    "runners.manage": "drain and revoke runners",
    "users.manage": "users, groups and their features",
}
ADMIN_FEATURES = frozenset({"users.manage", "runners.manage"})

USERS_NOTE = (
    "A new user and a reset password are temporary: the user changes them at the next login. "
    "The last enabled admin cannot be disabled, deleted or taken out of admins, and no one "
    "disables or deletes their own account."
)
GROUPS_NOTE = (
    "A group grants its features to every member at once; a user in several groups holds them "
    "all. admins always holds every feature, new ones included, and keeps at least one enabled "
    "member."
)
NAME_HINT = "1-64 lowercase letters, digits, dots, dashes or underscores"
PASSWORD_HINT = "At least 12 characters. Hand it over yourself: naos never shows or sends it again."  # noqa: S105


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _admins(groups: list[Row]) -> Row | None:
    return next((group for group in groups if group["builtin"]), None)


def granted(group: Row) -> list[str]:
    return list(FEATURES) if group["builtin"] else [f for f in FEATURES if f in group["features"]]


def _features_of(user: Row, groups: dict[str, Row]) -> tuple[bool, list[str]]:
    held = [groups[member["id"]] for member in user["groups"] if member["id"] in groups]
    if any(group["builtin"] for group in held):
        return True, list(FEATURES)
    every = {feature for group in held for feature in group["features"]}
    return False, [feature for feature in FEATURES if feature in every]


def users_shelf(users: list[Row], groups: list[Row]) -> Summary:
    disabled = sum(user["disabled_at"] is not None for user in users)
    changing = sum(user["must_change"] for user in users)
    admins = _admins(groups)
    return Summary(
        subtitle=(
            f"{_plural(len(users), 'user')} · {_plural(len(groups), 'group')} "
            f"· {changing} must change the password"
        ),
        values={
            "users": TileValue(
                str(len(users)), f"{len(users) - disabled} enabled · {disabled} disabled"
            ),
            "admins": TileValue(
                str(len(admins["members"]) if admins else 0), "in the admins group"
            ),
            "must_change": TileValue(str(changing), "password given by an admin"),
            "groups": TileValue(str(len(groups)), "grant features to members"),
        },
    )


def groups_shelf(users: list[Row], groups: list[Row], features: list[str]) -> Summary:
    builtin = sum(group["builtin"] for group in groups)
    members = {member["id"] for group in groups for member in group["members"]}
    alone = sum(not user["groups"] for user in users)
    return Summary(
        subtitle=(
            f"{_plural(len(groups), 'group')} · {_plural(len(members), 'user')} in a group "
            "· admins holds every feature"
        ),
        values={
            "groups": TileValue(
                str(len(groups)), f"{builtin} builtin · {len(groups) - builtin} made here"
            ),
            "members": TileValue(str(len(members)), "users in at least one group"),
            "features": TileValue(str(len(features)), "each one a kind of change"),
            "alone": TileValue(str(alone), "read everything, change nothing"),
        },
    )


@dataclass(frozen=True)
class Act:
    label: str
    href: str
    post: bool = False
    danger: bool = False


@dataclass(frozen=True)
class UserRow:
    id: str
    name: str
    short_id: str
    tone: Tone
    muted: bool
    pill: str
    pill_tone: Tone
    state_note: str
    groups: str
    groups_note: str
    tags: list[str]
    features_note: str
    password: str
    password_note: str
    created: str
    created_note: str
    acts: list[Act]


def _user_state(user: Row, now: int) -> tuple[str, Tone, str]:
    if user["disabled_at"] is not None:
        return "DISABLED", "red", f"since {format.ago(user['disabled_at'], now)}"
    if user["must_change"]:
        return "MUST CHANGE", "amber", "temporary password"
    return "ACTIVE", "green", "can log in"


def _acts(user: Row, own: bool) -> list[Act]:
    base = f"/users/{user['id']}"
    acts = [Act("Rename", f"{base}/rename"), Act("Reset password", f"{base}/password")]
    if own:
        return acts
    if user["disabled_at"] is None:
        acts.append(Act("Disable", f"{base}/disable"))
    else:
        acts.append(Act("Enable", f"{base}/enable", post=True))
    return [*acts, Act("Delete", f"{base}/delete", danger=True)]


def user_rows(users: list[Row], groups: list[Row], me: str, now: int) -> list[UserRow]:
    by_id = {group["id"]: group for group in groups}
    rows = []
    for user in users:
        pill, tone, note = _user_state(user, now)
        admin, features = _features_of(user, by_id)
        names = [member["name"] for member in user["groups"]]
        disabled = user["disabled_at"] is not None
        if admin:
            tags, features_note = ["all"], f"{_plural(len(FEATURES), 'feature')}"
        else:
            tags = features
            features_note = _plural(len(features), "feature") if features else "reads only"
        if disabled and features:
            features_note += " · none while disabled"
        changed = user["password_changed_at"]
        rows.append(
            UserRow(
                id=user["id"],
                name=user["name"],
                short_id=format.short_id(user["id"]),
                tone=tone,
                muted=disabled,
                pill=pill,
                pill_tone=tone,
                state_note=note,
                groups=", ".join(names) if names else "no group",
                groups_note=(
                    "builtin · every feature"
                    if admin and len(names) == 1
                    else (_plural(len(names), "group") if names else format.DASH)
                ),
                tags=tags,
                features_note=features_note,
                password=format.ago(changed, now) if changed else format.DASH,
                password_note="temporary" if user["must_change"] else "chosen by the user",
                created=format.ago(user["created_at"], now),
                created_note="you" if user["id"] == me else "",
                acts=_acts(user, user["id"] == me),
            )
        )
    return rows


def _user_matches(user: Row, state: UserState, admins: Row | None, query: str) -> bool:
    words = [user["name"], *(member["name"] for member in user["groups"])]
    if query and not any(query in word for word in words):
        return False
    in_admins = admins is not None and any(m["id"] == admins["id"] for m in user["groups"])
    disabled = user["disabled_at"] is not None
    return bool(
        {
            "all": True,
            "active": not disabled and not user["must_change"],
            "admins": in_admins,
            "must_change": user["must_change"],
            "disabled": disabled,
            "no_group": not user["groups"],
        }[state]
    )


def shown_users(users: list[Row], groups: list[Row], state: UserState, query: str) -> list[Row]:
    admins, query = _admins(groups), query.strip().lower()
    return [user for user in users if _user_matches(user, state, admins, query)]


@dataclass(frozen=True)
class GroupRow:
    id: str
    name: str
    short_id: str
    tone: Tone
    pill: str
    pill_tone: Tone
    kind_note: str
    members: str
    members_note: str
    tags: list[str]
    features_note: str
    created: str
    action: str


def group_rows(groups: list[Row], users: list[Row], now: int) -> list[GroupRow]:
    off = {user["id"] for user in users if user["disabled_at"] is not None}
    rows = []
    for group in groups:
        members = group["members"]
        pill_tone: Tone
        disabled = sum(member["id"] in off for member in members)
        if group["builtin"]:
            pill, pill_tone, note = "BUILTIN", "blue", "cannot be changed or deleted"
            tags, features_note = ["all"], "every feature, new ones too"
        else:
            pill, pill_tone = ("CUSTOM", "green") if members else ("EMPTY", "grey")
            note = "made here" if members else "no members yet"
            tags = granted(group)
            features_note = _plural(len(tags), "feature") if tags else "no feature · reads only"
        names = [member["name"] for member in members]
        shown = ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
        rows.append(
            GroupRow(
                id=group["id"],
                name=group["name"],
                short_id=format.short_id(group["id"]),
                tone="green" if members else "faint",
                pill=pill,
                pill_tone=pill_tone,
                kind_note=note,
                members=shown or "no members",
                members_note=(
                    _plural(len(names), "member") + (f" · {disabled} disabled" if disabled else "")
                    if names
                    else format.DASH
                ),
                tags=tags,
                features_note=features_note,
                created=format.ago(group["created_at"], now),
                action="View" if group["builtin"] else "Edit",
            )
        )
    return rows


def _group_matches(group: Row, state: GroupState, query: str) -> bool:
    words = [group["name"], *(m["name"] for m in group["members"]), *granted(group)]
    if query and not any(query in word for word in words):
        return False
    features = set(granted(group))
    return bool(
        {
            "all": True,
            "builtin": group["builtin"],
            "members": bool(group["members"]),
            "empty": not group["members"],
            "runs": any(feature.startswith("runs.") for feature in features),
            "admin": bool(features & ADMIN_FEATURES),
        }[state]
    )


def shown_groups(groups: list[Row], state: GroupState, query: str) -> list[Row]:
    query = query.strip().lower()
    return [group for group in groups if _group_matches(group, state, query)]


@dataclass(frozen=True)
class FeatureBox:
    key: str
    note: str
    checked: bool


@dataclass(frozen=True)
class Member:
    id: str
    name: str
    disabled: bool


@dataclass(frozen=True)
class GroupForm:
    id: str
    name: str
    builtin: bool
    features: list[FeatureBox]
    members: list[Member]
    candidates: list[Member]
    subject: str


def group_form(
    group: Row | None, users: list[Row], chosen: list[str] | None = None, name: str | None = None
) -> GroupForm:
    off = {user["id"] for user in users if user["disabled_at"] is not None}
    held = granted(group) if group else []
    picked = set(held if chosen is None else chosen)
    members = [
        Member(member["id"], member["name"], member["id"] in off)
        for member in (group["members"] if group else [])
    ]
    inside = {member.id for member in members}
    candidates = [
        Member(user["id"], user["name"], user["id"] in off)
        for user in users
        if user["id"] not in inside
    ]
    subject = ""
    if group is not None:
        subject = (
            f"Group {format.short_id(group['id'])} · {_plural(len(members), 'member')}. "
            "A change reaches every member at their next request."
        )
    return GroupForm(
        id=group["id"] if group else "",
        name=(group["name"] if group else "") if name is None else name,
        builtin=bool(group and group["builtin"]),
        features=[FeatureBox(key, note, key in picked) for key, note in FEATURES.items()],
        members=members,
        candidates=candidates,
        subject=subject,
    )


def user_subject(user: Row) -> str:
    groups = ", ".join(member["name"] for member in user["groups"]) or "no group"
    return f"User {format.short_id(user['id'])} · {groups}"
