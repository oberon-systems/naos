import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

UNITS = {"": 1 << 30, "gib": 1 << 30, "gb": 10**9, "mib": 1 << 20, "mb": 10**6}
SIZE = re.compile(r"^(\d{1,12}(?:\.\d{1,6})?)\s*([a-z]*)$", re.ASCII)


@dataclass(frozen=True)
class Draft:
    id: str = ""
    version: str = ""
    digest: str = ""
    url: str = ""
    name: str = ""
    size: str = ""
    built: str = ""
    # The text of the build's agents manifest, read by the browser from the chosen file.
    manifest: str = ""
    manifest_name: str = ""


def draft(form: dict[str, str]) -> Draft:
    return Draft(**{key: form.get(key, "").strip() for key in Draft.__dataclass_fields__})


# A bare number is GiB, the unit the list and the popup show.
def _bytes(size: str) -> int:
    found = SIZE.match(size.lower())
    if found is None or found[2] not in UNITS:
        raise ValueError(f"size {size} is not a number of GiB, GB, MiB or MB")
    return round(float(found[1]) * UNITS[found[2]])


def _day(built: str) -> int:
    try:
        return int(datetime.strptime(built, "%Y-%m-%d").replace(tzinfo=UTC).timestamp())
    except ValueError:
        raise ValueError(f"build date {built} is not a YYYY-MM-DD date") from None


def _manifest(text: str) -> dict[str, Any]:
    try:
        found = json.loads(text)
    except ValueError:
        found = None
    if not isinstance(found, dict) or not isinstance(found.get("agents"), list):
        raise ValueError("the agents manifest is not the json file the image build writes")
    return found


def manifest_note(entry: Draft) -> str:
    """What the chosen manifest states, before it is posted; empty without one."""
    if not entry.manifest:
        return ""
    try:
        found = _manifest(entry.manifest)
    except ValueError as err:
        return str(err)
    names = sorted(str(agent.get("name")) for agent in found["agents"] if isinstance(agent, dict))
    listed = " \u00b7 ".join(names)
    read = f"read {len(names)} agent{'' if len(names) == 1 else 's'}: {listed}"
    if not entry.digest:
        return read
    matches = entry.digest == f"sha256:{found.get('sha256')}"
    return f"{read} \u00b7 {'sha256 matches' if matches else 'its sha256 is not the digest'}"


# The api validates every field again; this only turns what a person types into its body.
def body(entry: Draft) -> dict[str, Any]:
    found: dict[str, Any] = {
        "id": entry.id,
        "version": entry.version,
        "digest": entry.digest,
        "url": entry.url,
    }
    if entry.name:
        found["name"] = entry.name
    if entry.size:
        found["size_bytes"] = _bytes(entry.size)
    if entry.built:
        found["built_at"] = _day(entry.built)
    if entry.manifest:
        found["manifest"] = _manifest(entry.manifest)
    return found
