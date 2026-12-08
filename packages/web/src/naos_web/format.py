import re
import time

DASH = "\u2014"
MINUTE = 60
HOUR = 3600
DAY = 86400


def coarse(seconds: int) -> str:
    if seconds < MINUTE:
        return f"{seconds}s"
    if seconds < HOUR:
        return f"{seconds // MINUTE}m"
    if seconds < DAY:
        return f"{seconds // HOUR}h"
    return f"{seconds // DAY}d"


def ago(then: int | None, now: int) -> str:
    if then is None:
        return DASH
    return f"{coarse(max(now - then, 0))} ago"


# A heartbeat is read in seconds while it is still recent; past that the age is the point.
def heartbeat_ago(then: int | None, now: int) -> str:
    if then is None:
        return "no heartbeat"
    seconds = max(now - then, 0)
    return f"hb {seconds}s ago" if seconds < 10 * MINUTE else f"hb {coarse(seconds)} ago"


def duration(started_at: int | None, finished_at: int | None, now: int) -> str:
    if started_at is None:
        return DASH
    seconds = max((finished_at if finished_at is not None else now) - started_at, 0)
    return f"{seconds // HOUR:02d}:{seconds % HOUR // MINUTE:02d}:{seconds % MINUTE:02d}"


def lease_left(acquired_at: int | None, expires_at: int | None, now: int) -> str:
    if acquired_at is None or expires_at is None:
        return "lease expired \u00b7 fenced"
    return f"lease {max(expires_at - now, 0)}s of {max(expires_at - acquired_at, 0)}s"


def lease_percent(acquired_at: int | None, expires_at: int | None, now: int) -> int:
    if acquired_at is None or expires_at is None or expires_at <= acquired_at:
        return 0
    left = max(min(expires_at - now, expires_at - acquired_at), 0)
    return round(100 * left / (expires_at - acquired_at))


def slots(capacity: int | None, held: int) -> str:
    return f"{DASH} slots" if capacity is None else f"{held} / {capacity} slots"


def fine(seconds: int) -> str:
    if seconds < HOUR:
        return coarse(seconds)
    unit, rest, small = (HOUR, MINUTE, "m") if seconds < DAY else (DAY, HOUR, "h")
    head = coarse(seconds - seconds % unit)
    tail = seconds % unit // rest
    return f"{head} {tail}{small}" if tail else head


def left(then: int, now: int) -> int:
    return max(then - now, 0)


def grouped(number: int) -> str:
    return f"{number:,}".replace(",", " ")


def short_id(identifier: str) -> str:
    return identifier[:10]


# What content.js spells out, and line breaks and tabs too: a guest path shows every character.
_HIDDEN = re.compile(
    "[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060\u2066-\u2069\ufeff]"
)


def spelled(text: str) -> str:
    def escaped(match: re.Match[str]) -> str:
        code = ord(match[0])
        return f"\\u{code:04x}" if code > 0xFF else f"\\x{code:02x}"

    return _HIDDEN.sub(escaped, text)


def clock(then: int) -> str:
    return time.strftime("%H:%M UTC", time.gmtime(then))
