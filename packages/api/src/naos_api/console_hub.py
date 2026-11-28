import asyncio
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress

VIEWER_BYTES = 4 * 1024 * 1024
OUTBOX_BYTES = 1024 * 1024


class OutboxFull(Exception):
    """The runner has stopped reading what the viewers send it."""


class Outbox:
    """Keys and sizes on their way to the runner, capped: offered from any loop, so the
    count is kept under a lock and the queue is fed through its own loop."""

    def __init__(self, limit: int = OUTBOX_BYTES) -> None:
        self._queue: asyncio.Queue[bytes | str] = asyncio.Queue()
        self._limit = limit
        self._held = 0
        self._lock = threading.Lock()

    def offer(self, frame: bytes | str) -> bool:
        with self._lock:
            if self._held + len(frame) > self._limit:
                return False
            self._held += len(frame)
            return True

    def put(self, frame: bytes | str) -> None:
        self._queue.put_nowait(frame)

    async def get(self) -> bytes | str:
        frame = await self._queue.get()
        with self._lock:
            self._held -= len(frame)
        return frame


class Output:
    """Raw console bytes and their offsets, capped: a viewer that falls behind loses what it
    held and gets None, its cue to resync from the store."""

    def __init__(self, limit: int = VIEWER_BYTES) -> None:
        self._queue: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue()
        self._limit = limit
        self._held = 0
        self._behind = False

    def put(self, item: tuple[int, bytes]) -> None:
        # an empty item would sit in the queue uncounted, so it never enters
        if self._behind or not item[1]:
            return
        if self._held + len(item[1]) > self._limit:
            while not self._queue.empty():
                self._queue.get_nowait()
            self._held, self._behind = 0, True
            self._queue.put_nowait(None)
            return
        self._held += len(item[1])
        self._queue.put_nowait(item)

    async def get(self) -> tuple[int, bytes] | None:
        item = await self._queue.get()
        if item is None:
            self._behind = False
            return None
        self._held -= len(item[1])
        return item


# The live terminal is fed from here and not from the store: the store keeps the
# text and drops what only redrew the screen, while a terminal needs every byte of
# a redraw, a lone echoed space included. What a viewer types never reaches the
# database either - it is handed to the runner's socket in memory and forgotten.
#
# Every socket registers the loop it runs in, because two of them need not share
# one: a queue belongs to its own loop and is fed through it.
class ConsoleHub:
    def __init__(self) -> None:
        self._viewers: dict[str, set[tuple[asyncio.AbstractEventLoop, Output]]] = {}
        self._runners: dict[str, tuple[asyncio.AbstractEventLoop, Outbox]] = {}

    @contextmanager
    def viewer(self, run_id: str) -> Iterator[Output]:
        entry = (asyncio.get_running_loop(), Output())
        self._viewers.setdefault(run_id, set()).add(entry)
        try:
            yield entry[1]
        finally:
            watching = self._viewers.get(run_id, set())
            watching.discard(entry)
            if not watching:
                self._viewers.pop(run_id, None)

    # One runner holds a run at a time, so a second socket for it replaces the first.
    @contextmanager
    def runner(self, run_id: str) -> Iterator[Outbox]:
        entry = (asyncio.get_running_loop(), Outbox())
        self._runners[run_id] = entry
        try:
            yield entry[1]
        finally:
            if self._runners.get(run_id) is entry:
                self._runners.pop(run_id, None)

    def attached(self, run_id: str) -> bool:
        return run_id in self._runners

    def publish(self, run_id: str, offset: int, data: bytes) -> None:
        for loop, output in list(self._viewers.get(run_id, set())):
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(output.put, (offset, data))

    def to_runner(self, run_id: str, frame: bytes | str) -> bool:
        entry = self._runners.get(run_id)
        if entry is None:
            return False
        loop, outbox = entry
        if not outbox.offer(frame):
            raise OutboxFull(run_id)
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(outbox.put, frame)
        return True
