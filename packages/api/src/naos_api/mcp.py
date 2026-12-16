import json
import re
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Annotated, Any, Literal

from pydantic import Field, StrictInt

from naos_api.errors import PolicyError
from naos_api.network import resolve_host
from naos_api.spec import StrictModel

MAX_RULES = 256
MAX_ARGUMENTS = 16
MAX_CONSTRAINT = 4096
MAX_DEPTH = 8
MAX_URL = 2048
BUILT_IN = ("shell", "network", "secrets", "grants", "a2a", "browser")

ServerName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")]
# A trailing * names every tool that starts with what precedes it.
ToolName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,128}\*?$")]
ResourcePrefix = Annotated[str, Field(pattern=r"^[a-z][a-z0-9+.-]*:[\x21-\x7e]{1,2048}$")]
RawUrl = Annotated[str, Field(min_length=1, max_length=MAX_URL)]

ArgumentName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
Pattern = Annotated[str, Field(min_length=1, max_length=512)]
PerMinute = Annotated[StrictInt, Field(ge=1, le=600)]
PerRun = Annotated[StrictInt, Field(ge=1, le=1_000_000)]

ANY_TOOL = "*"
_PATH = {"path": "string"}
_TARGET = {"element": "string", "target": "string"}
# What a rule may name on a built-in server.
TOOLS: dict[str, dict[str, dict[str, str]]] = {
    "shell": {
        "read_file": _PATH,
        "list_dir": _PATH,
        "grep": _PATH | {"pattern": "string"},
        "git_status": _PATH,
        "git_diff": _PATH,
    },
    "network": {
        "http_request": {"method": "string", "url": "string", "headers": "object", "body": "string"}
    },
    "secrets": {"list": {}, "get": {"name": "string"}},
    "grants": {
        "request": {
            "kind": "string",
            "protocol": "string",
            "host": "string",
            "server": "string",
            "tool": "string",
            "capability": "string",
            "reason": "string",
        },
        "list": {},
    },
    "a2a": {
        "peers": {},
        "send": {"peer": "string", "skill": "string", "input": "object", "wait_seconds": "integer"},
        "get": {"task_id": "string", "wait_seconds": "integer"},
        "cancel": {"task_id": "string"},
    },
    "browser": {
        "navigate": {"url": "string"},
        "navigate_back": {},
        "snapshot": {"target": "string", "depth": "number", "boxes": "boolean"},
        "take_screenshot": _TARGET | {"type": "string", "fullPage": "boolean"},
        "click": _TARGET | {"doubleClick": "boolean", "button": "string", "modifiers": "array"},
        "type": _TARGET | {"text": "string", "submit": "boolean", "slowly": "boolean"},
        "press_key": {"key": "string"},
        "hover": _TARGET,
        "select_option": _TARGET | {"values": "array"},
        "wait_for": {"time": "number", "text": "string", "textGone": "string"},
        "tabs": {"action": "string", "index": "number", "url": "string"},
        "close": {},
    },
}
SECRET_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_JSON_TYPES = ("string", "number", "integer", "boolean", "object", "array", "null")
_COUNTS = ("minLength", "maxLength")
_BOUNDS = ("minimum", "maximum")
# The broker's engine has no lookaround, backreference, conditional, atomic group or possessive.
_UNSHARED = ("(?=", "(?!", "(?<=", "(?<!", "(?P=", "(?(", "(?>")

_URL = re.compile(r"https://([^/:?#@\[\]]+)(?::([0-9]{1,5}))?(/[\x21-\x7e]*)?")
_PLAIN = re.compile(r"http://([0-9.]+|\[[0-9A-Fa-f:.]+\])(?::([0-9]{1,5}))?(/[\x21-\x7e]*)?")


class ConstraintIn(StrictModel):
    equals: Any = None
    prefix: Pattern | None = None
    regex: Pattern | None = None
    schema_: dict[str, Any] | None = Field(default=None, alias="schema")


class RuleIn(StrictModel):
    server: ServerName
    tool: ToolName | Literal["*"] | None = None
    resource: ResourcePrefix | None = None
    effect: Literal["allow", "deny"]
    arguments: Annotated[dict[ArgumentName, ConstraintIn], Field(max_length=MAX_ARGUMENTS)] = {}
    max_calls_per_minute: PerMinute | None = None
    max_calls: PerRun | None = None


class McpPolicyIn(StrictModel):
    rules: Annotated[list[RuleIn], Field(max_length=MAX_RULES)] = []


class McpPolicy(StrictModel):
    rules: list[dict[str, Any]]


def https_url(raw: str, what: str = "server") -> str:
    match = _URL.fullmatch(raw)
    if match is None or "?" in raw or "#" in raw:
        raise PolicyError(
            f"{what} url {raw!r} must be https without userinfo, query or fragment",
            code="url_not_https",
        )
    host, port, path = match.groups()
    if port is not None and not 0 < int(port) < 65536:
        raise PolicyError(f"{what} url {raw!r} has an invalid port", code="url_port_invalid")
    authority = resolve_host(host) + (f":{int(port)}" if port and int(port) != 443 else "")
    return f"https://{authority}{path or '/'}"


def server_url(raw: str) -> str:
    """https to a hostname, or plain http to a literal address the runner decides on."""
    if not raw.startswith("http://"):
        return https_url(raw)
    refused = PolicyError(
        f"server url {raw!r} over plain http must name a literal address, "
        "without userinfo, query or fragment",
        code="url_plain_http_invalid",
    )
    match = _PLAIN.fullmatch(raw)
    if match is None or "?" in raw or "#" in raw:
        raise refused
    host, port, path = match.groups()
    try:
        address = ip_address(host.removeprefix("[").removesuffix("]"))
    except ValueError:
        raise refused from None
    if (address.version == 6) != host.startswith("[") or (
        port is not None and not 0 < int(port) < 65536
    ):
        raise refused
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    # Link-local holds a cloud's metadata service; the others are no single host at all.
    if (
        address.is_unspecified
        or address.is_multicast
        or address.is_link_local
        or address == IPv4Address("255.255.255.255")
    ):
        raise PolicyError(
            f"server url {raw!r} names an address naos never reaches",
            code="url_address_unreachable",
        )
    shown = f"[{address}]" if address.version == 6 else str(address)
    authority = shown + (f":{int(port)}" if port and int(port) != 80 else "")
    return f"http://{authority}{path or '/'}"


def _shared_regex(pattern: str, what: str) -> None:
    try:
        re.compile(pattern)
    except re.error:
        raise PolicyError(f"{what} has an invalid pattern", code="mcp_pattern_invalid") from None
    index, in_class = 0, False
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            escaped = pattern[index + 1]
            if escaped in "123456789ZG":
                raise PolicyError(
                    f"{what} uses \\{escaped}, which the broker does not support",
                    code="mcp_pattern_unsupported",
                )
            index += 2
            continue
        if char in "[]":
            in_class = char == "["
        possessive = char in "*+?}" and pattern[index + 1 : index + 2] == "+"
        if not in_class and (pattern.startswith(_UNSHARED, index) or possessive):
            raise PolicyError(
                f"{what} uses a construct the broker does not support",
                code="mcp_pattern_unsupported",
            )
        index += 1


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    return "array" if isinstance(value, list) else "object"


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _schema(node: Any, what: str, depth: int = 0) -> None:
    if not isinstance(node, dict) or depth > MAX_DEPTH:
        raise PolicyError(
            f"{what} has a schema that is not an object or nests too deep",
            code="mcp_schema_invalid",
        )
    for key, value in node.items():
        valid = True
        if key == "type":
            types = value if isinstance(value, list) else [value]
            valid = bool(types) and all(item in _JSON_TYPES for item in types)
        elif key == "enum":
            valid = isinstance(value, list) and bool(value)
        elif key in _BOUNDS:
            valid = _number(value)
        elif key in _COUNTS:
            valid = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        elif key == "pattern":
            valid = isinstance(value, str)
            if valid:
                _shared_regex(value, what)
        elif key == "required":
            valid = isinstance(value, list) and all(isinstance(item, str) for item in value)
        elif key == "items" or (key == "additionalProperties" and not isinstance(value, bool)):
            _schema(value, what, depth + 1)
        elif key == "properties":
            valid = isinstance(value, dict)
            for child in value.values() if valid else ():
                _schema(child, what, depth + 1)
        elif key not in ("const", "additionalProperties"):
            raise PolicyError(
                f"{what} uses the schema keyword {key!r}, which is not supported",
                code="mcp_schema_keyword_unsupported",
            )
        if not valid:
            raise PolicyError(
                f"{what} has an invalid schema keyword {key!r}", code="mcp_schema_keyword_invalid"
            )


def _constraint(constraint: ConstraintIn, what: str) -> dict[str, Any]:
    kinds = constraint.model_fields_set
    if len(kinds) != 1:
        raise PolicyError(
            f"{what} must set exactly one of equals, prefix, regex and schema",
            code="mcp_constraint_ambiguous",
        )
    (kind,) = kinds
    value = getattr(constraint, kind)
    if value is None and kind != "equals":
        raise PolicyError(f"{what} has an empty {kind.rstrip('_')}", code="mcp_constraint_empty")
    resolved = {kind.rstrip("_"): value}
    # Measured before the walk, so a broad schema is refused before any of it is compiled.
    if len(json.dumps(resolved)) > MAX_CONSTRAINT:
        raise PolicyError(f"{what} is too large", code="mcp_constraint_too_large")
    if kind == "regex":
        _shared_regex(value, what)
    if kind == "schema_":
        _schema(value, what)
    return resolved


def _fits(constraint: dict[str, Any], kind: str) -> bool:
    if "equals" in constraint:
        return _json_type(constraint["equals"]) == kind
    if "schema" in constraint:
        named = constraint["schema"].get("type", kind)
        return kind in (named if isinstance(named, list) else [named])
    return kind == "string"


def _built_in(rule: RuleIn, arguments: dict[str, dict[str, Any]], what: str) -> None:
    if rule.resource is not None:
        raise PolicyError(
            f"{what} names a resource of the built-in server {rule.server}",
            code="mcp_builtin_resource",
        )
    tools = TOOLS[rule.server]
    if rule.tool is not None and rule.tool != ANY_TOOL and rule.tool.endswith(ANY_TOOL):
        raise PolicyError(
            f"{what} names tools of the built-in server {rule.server} by prefix",
            code="mcp_builtin_tool_prefix",
        )
    if rule.tool != ANY_TOOL and rule.tool not in tools:
        raise PolicyError(
            f"{what} names the unknown tool {rule.tool} of {rule.server}", code="mcp_tool_unknown"
        )
    named = list(tools.values()) if rule.tool == ANY_TOOL else [tools[rule.tool]]
    if not named:
        raise PolicyError(
            f"{what} can never match: {rule.server} has no tools", code="mcp_rule_never_matches"
        )
    for name, constraint in arguments.items():
        kinds = {tool[name] for tool in named if name in tool}
        if not kinds:
            raise PolicyError(
                f"{what} names the unknown argument {name} of {rule.server}",
                code="mcp_argument_unknown",
            )
        if not any(_fits(constraint, kind) for kind in kinds):
            raise PolicyError(
                f"{what} can never match: {name} is of type {sorted(kinds)[0]}",
                code="mcp_rule_never_matches",
            )


# A secret is granted by its exact name, so the agent can never widen what it reads.
def _grant(rule: RuleIn, arguments: dict[str, dict[str, Any]], what: str) -> None:
    if rule.effect != "allow" or rule.tool == "list":
        return
    name = arguments.get("name", {}).get("equals")
    if rule.tool == ANY_TOOL or not isinstance(name, str) or not SECRET_NAME.fullmatch(name):
        raise PolicyError(
            f"{what} must grant secrets get by name equals one exact secret name",
            code="mcp_secret_grant_inexact",
        )


def granted_secrets(document: dict[str, Any]) -> list[str]:
    return sorted(
        {
            rule["arguments"]["name"]["equals"]
            for rule in document["rules"]
            if rule["server"] == "secrets" and rule["effect"] == "allow" and rule["tool"] == "get"
        }
    )


def _rule(rule: RuleIn, index: int) -> dict[str, Any]:
    what = f"rule {index}"
    if (rule.tool is None) == (rule.resource is None):
        raise PolicyError(
            f"{what} must name either a tool or a resource", code="mcp_rule_target_missing"
        )
    budgets = rule.max_calls_per_minute is not None or rule.max_calls is not None
    if budgets and (rule.effect == "deny" or rule.resource is not None):
        raise PolicyError(
            f"{what} carries a budget, which only an allow rule of a tool may",
            code="mcp_budget_misplaced",
        )
    arguments = {
        name: _constraint(rule.arguments[name], f"{what} argument {name}")
        for name in sorted(rule.arguments)
    }
    if rule.server in BUILT_IN:
        _built_in(rule, arguments, what)
    if rule.server == "secrets":
        _grant(rule, arguments, what)
    if rule.resource is not None:
        if arguments:
            raise PolicyError(
                f"{what} names a resource and cannot constrain arguments",
                code="mcp_resource_arguments",
            )
        return {"server": rule.server, "resource": rule.resource, "effect": rule.effect}
    return {
        "server": rule.server,
        "tool": rule.tool,
        "effect": rule.effect,
        "arguments": arguments,
        "max_calls_per_minute": rule.max_calls_per_minute,
        "max_calls": rule.max_calls,
    }


def _order(rule: dict[str, Any]) -> tuple[str, bool, str, str]:
    name = rule.get("tool") or rule["resource"]
    return rule["server"], "resource" in rule, name, json.dumps(rule, sort_keys=True)


def _covered(rule: dict[str, Any], rules: list[dict[str, Any]]) -> bool:
    for other in rules:
        if other["effect"] != "deny" or other["server"] != rule["server"]:
            continue
        if "resource" in rule:
            covered = rule["resource"].startswith(other.get("resource", "\x00"))
        else:
            covered = covers(other.get("tool"), rule["tool"]) and not other["arguments"]
        if covered:
            return True
    return False


def covers(pattern: str | None, tool: str) -> bool:
    """Whether a rule naming `pattern` reaches every tool that `tool` names."""
    if pattern is None:
        return False
    if pattern in (tool, ANY_TOOL):
        return True
    return pattern.endswith(ANY_TOOL) and tool.startswith(pattern[:-1])


def external_servers(document: dict[str, Any], effect: str | None = None) -> list[str]:
    return sorted(
        {
            rule["server"]
            for rule in document["rules"]
            if rule["server"] not in BUILT_IN and effect in (None, rule["effect"])
        }
    )


def resolve_mcp_policy(policy: McpPolicyIn) -> McpPolicy:
    if not policy.rules:
        raise PolicyError("an mcp policy must hold at least one rule", code="mcp_policy_empty")
    unique = {
        json.dumps(rule, sort_keys=True): rule
        for rule in (_rule(rule, index) for index, rule in enumerate(policy.rules))
    }
    rules = sorted(unique.values(), key=_order)
    allowed = [rule for rule in rules if rule["effect"] == "allow"]
    for rule in allowed:
        if _covered(rule, rules):
            raise PolicyError(
                f"rule {rules.index(rule)} of the stored policy is always denied",
                code="mcp_rule_always_denied",
            )
    # A resources/read is routed by prefix, so one URI must never match two servers.
    prefixes = [(rule["server"], rule["resource"]) for rule in allowed if "resource" in rule]
    for index, (server, prefix) in enumerate(prefixes):
        for other, taken in prefixes[index + 1 :]:
            if other != server and (taken.startswith(prefix) or prefix.startswith(taken)):
                raise PolicyError(
                    f"resource {prefix!r} of {server} overlaps a resource of {other}",
                    code="mcp_resource_overlap",
                )
    return McpPolicy(rules=rules)
