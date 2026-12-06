import asyncio
from collections.abc import Generator, Iterator
from contextlib import contextmanager, suppress

from fastapi import Request

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


# Each runner holds one socket here; a change of what it should run wakes it at once
# instead of at its next heartbeat. Like the console hub it lives in one process.
class WakeHub:
    def __init__(self) -> None:
        self._runners: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}

    # A second socket of the same runner replaces the first.
    @contextmanager
    def runner(self, runner_id: str) -> Iterator[asyncio.Event]:
        entry = (asyncio.get_running_loop(), asyncio.Event())
        self._runners[runner_id] = entry
        try:
            yield entry[1]
        finally:
            if self._runners.get(runner_id) is entry:
                self._runners.pop(runner_id, None)

    def wake_all(self) -> None:
        for loop, event in list(self._runners.values()):
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(event.set)


def wake_runners(request: Request) -> Generator[None]:
    yield
    if request.method not in SAFE_METHODS:
        request.app.state.wake_hub.wake_all()
