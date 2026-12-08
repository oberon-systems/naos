import hashlib

import fakeredis
import redis

LIMIT = 10
WINDOW_SECONDS = 900


class Attempts:
    """Failed logins per name: past LIMIT within the window the name is refused until it ends."""

    def __init__(self, url: str | None) -> None:
        self.store: redis.Redis = redis.Redis.from_url(url) if url else fakeredis.FakeRedis()

    @staticmethod
    def _key(name: str) -> str:
        return f"naos:login:{hashlib.sha256(name.encode()).hexdigest()}"

    def locked(self, name: str) -> bool:
        count = self.store.get(self._key(name))
        return count is not None and int(count) >= LIMIT

    def failed(self, name: str) -> None:
        key = self._key(name)
        if self.store.incr(key) == 1:
            self.store.expire(key, WINDOW_SECONDS)

    def clear(self, name: str) -> None:
        self.store.delete(self._key(name))
