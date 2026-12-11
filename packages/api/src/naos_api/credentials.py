import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass

from sqlmodel import Session

from naos_api.models import OperatorCredential
from naos_api.nonces import Nonces

CREDENTIAL_SECONDS = 3600
# A credential renewed from a credential keeps its login time, so the chain ends here.
SESSION_SECONDS = 12 * 3600
WINDOW_SECONDS = 300
# kid.user.generation.expires_at.login_at.random
CREDENTIAL = re.compile(
    r"([A-Za-z0-9_-]{1,32})\.(usr_[0-9a-f]{32})\.([0-9]{1,10})\.([0-9]{1,12})\.([0-9]{1,12})"
    r"\.[0-9a-f]{32}"
)
TIMESTAMP = re.compile(r"[0-9]{1,12}")
NONCE = re.compile(r"[0-9a-f]{32}")
SIGNATURE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Issued:
    credential: str
    key: str
    expires_at: int


@dataclass(frozen=True)
class Signed:
    credential: str
    timestamp: str
    nonce: str
    signature: str


def generation(session: Session, user_id: str) -> int:
    row = session.get(OperatorCredential, user_id)
    return row.generation if row is not None else 0


# Ends every credential of the user; the caller commits.
def bump(session: Session, user_id: str, now: int) -> None:
    row = session.get(OperatorCredential, user_id) or OperatorCredential(
        id=user_id, generation=0, updated_at=now
    )
    row.generation += 1
    row.updated_at = now
    session.add(row)


# The key is derived again on every request, so the API keeps nothing per credential.
def key_of(keys: dict[str, str], credential: str) -> str | None:
    master = keys.get(credential.split(".", 1)[0])
    if master is None:
        return None
    return hmac.new(bytes.fromhex(master), credential.encode(), hashlib.sha256).hexdigest()


# The login behind a credential, past the credential's own hour: no logout since, and
# its renewals not run out.
def login_holds(session: Session, credential: str, now: int) -> bool:
    parsed = CREDENTIAL.fullmatch(credential)
    return (
        parsed is not None
        and int(parsed[5]) + SESSION_SECONDS > now
        and int(parsed[3]) == generation(session, parsed[2])
    )


def logged_in_at(credential: str) -> int | None:
    parsed = CREDENTIAL.fullmatch(credential)
    return int(parsed[5]) if parsed is not None else None


def user_of(credential: str) -> str | None:
    parsed = CREDENTIAL.fullmatch(credential)
    return parsed[2] if parsed is not None else None


def issue(
    session: Session,
    keys: dict[str, str],
    kid: str,
    user_id: str,
    now: int,
    login_at: int | None = None,
) -> Issued:
    login = now if login_at is None else login_at
    expires_at = min(now + CREDENTIAL_SECONDS, login + SESSION_SECONDS)
    held = f"{generation(session, user_id)}.{expires_at}.{login}"
    credential = f"{kid}.{user_id}.{held}.{secrets.token_hex(16)}"
    key = key_of(keys, credential)
    if key is None:
        raise ValueError("the issuing master key is not configured")
    return Issued(credential=credential, key=key, expires_at=expires_at)


def signature(key: str, method: str, target: str, timestamp: str, nonce: str, body: bytes) -> str:
    message = "\n".join(
        [method.upper(), target, timestamp, nonce, hashlib.sha256(body).hexdigest()]
    )
    return hmac.new(key.encode(), message.encode(), hashlib.sha256).hexdigest()


def headers(issued: Issued, method: str, target: str, body: bytes, now: int) -> dict[str, str]:
    timestamp, nonce = str(now), secrets.token_hex(16)
    return {
        "X-Credential": issued.credential,
        "X-Timestamp": timestamp,
        "X-Nonce": nonce,
        "X-Signature": signature(issued.key, method, target, timestamp, nonce, body),
    }


def current(session: Session, credential: str, now: int) -> bool:
    """A credential verified before still holds: not expired, and no logout since."""
    parsed = CREDENTIAL.fullmatch(credential)
    return (
        parsed is not None
        and int(parsed[4]) > now
        and int(parsed[3]) == generation(session, parsed[2])
    )


def verify(
    session: Session,
    keys: dict[str, str],
    nonces: Nonces,
    signed: Signed,
    method: str,
    target: str,
    body: bytes,
    now: int,
) -> str | None:
    """The user a signed request comes from, or None when it does not hold."""
    # Every field is checked by pattern first, so no input reaches a compare it would break.
    parsed = CREDENTIAL.fullmatch(signed.credential)
    if parsed is None or not all(
        pattern.fullmatch(value)
        for pattern, value in (
            (TIMESTAMP, signed.timestamp),
            (NONCE, signed.nonce),
            (SIGNATURE, signed.signature),
        )
    ):
        return None
    if abs(now - int(signed.timestamp)) > WINDOW_SECONDS or int(parsed[4]) <= now:
        return None
    key = key_of(keys, signed.credential)
    if key is None or int(parsed[3]) != generation(session, parsed[2]):
        return None
    expected = signature(key, method, target, signed.timestamp, signed.nonce, body)
    if not hmac.compare_digest(expected, signed.signature):
        return None
    return parsed[2] if nonces.first(signed.nonce, WINDOW_SECONDS * 2) else None
