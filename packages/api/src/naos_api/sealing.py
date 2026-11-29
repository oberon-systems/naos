"""How a secret value is stored: AES-256-GCM text that names its key and fits one row only."""

import os
import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Mapping
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from naos_api.errors import SecretKeyError
from naos_api.settings import get_settings

VERSION = "v1"
NONCE_BYTES = 12
# The body is at least a nonce and a tag, 28 bytes or 40 characters of base64.
SEALED = re.compile(rf"{VERSION}\.([A-Za-z0-9_-]{{1,32}})\.([A-Za-z0-9_-]{{38,}}={{0,2}})")


class UnsealError(Exception):
    """A stored value that cannot be opened; its text never carries the value."""


def is_sealed(text: object) -> bool:
    return isinstance(text, str) and SEALED.fullmatch(text) is not None


# The version and the key are bound in as well, so neither can be changed on a stored value.
def _bound(kid: str, owner: str) -> bytes:
    return f"naos-secret:{VERSION}:{kid}:{owner}".encode()


@dataclass(frozen=True)
class Keyring:
    keys: Mapping[str, str] = field(repr=False)
    kid: str | None

    def seal(self, owner: str, value: str) -> str:
        key = self.keys.get(self.kid) if self.kid else None
        if self.kid is None or key is None:
            raise SecretKeyError(
                "no key to encrypt secrets: set NAOS_SECRET_KEYS and NAOS_SECRET_KID"
            )
        nonce = os.urandom(NONCE_BYTES)
        sealed = AESGCM(bytes.fromhex(key)).encrypt(nonce, value.encode(), _bound(self.kid, owner))
        return f"{VERSION}.{self.kid}.{urlsafe_b64encode(nonce + sealed).decode()}"

    def open(self, owner: str, text: str) -> str:
        parts = SEALED.fullmatch(text)
        if parts is None:
            raise UnsealError("the stored value is not encrypted")
        kid, body = parts.groups()
        key = self.keys.get(kid)
        if key is None:
            raise UnsealError(f"NAOS_SECRET_KEYS holds no key {kid}")
        try:
            raw = urlsafe_b64decode(body)
            opened = AESGCM(bytes.fromhex(key)).decrypt(
                raw[:NONCE_BYTES], raw[NONCE_BYTES:], _bound(kid, owner)
            )
        except (InvalidTag, ValueError):
            raise UnsealError(
                f"key {kid} does not open it: another key, another row or a damaged value"
            ) from None
        return opened.decode()


def keyring() -> Keyring:
    settings = get_settings()
    return Keyring(settings.secret_keys, settings.secret_kid)
