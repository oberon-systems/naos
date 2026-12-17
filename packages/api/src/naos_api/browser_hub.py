import asyncio
import json
import threading
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass

from naos_api.audit import Who
from naos_api.console_hub import Outbox, OutboxFull

TEXTS = 64


@dataclass(frozen=True)
class Holder:
    owner: str
    who: Who


class Viewer:
    """What one operator's socket is about to get: every state change, and only the newest frame
    of the browser, so a slow viewer skips frames instead of piling them up."""

    def __init__(self, owner: str) -> None:
        self.owner = owner
        self._frame: bytes | None = None
        self._texts: deque[str] = deque(maxlen=TEXTS)
        self._ready = asyncio.Event()

    def frame(self, data: bytes) -> None:
        self._frame = data
        self._ready.set()

    def text(self, text: str) -> None:
        self._texts.append(text)
        self._ready.set()

    async def get(self) -> bytes | str:
        while True:
            if self._texts:
                return self._texts.popleft()
            if self._frame is not None:
                frame, self._frame = self._frame, None
                return frame
            self._ready.clear()
            await self._ready.wait()


# Frames and input pass through memory only: nothing the browser shows or the operator types
# is stored or logged. Who holds the browser is kept here too, for the life of the process.
class BrowserHub:
    def __init__(self) -> None:
        self._viewers: dict[str, set[tuple[asyncio.AbstractEventLoop, Viewer]]] = {}
        self._runners: dict[str, tuple[asyncio.AbstractEventLoop, Outbox]] = {}
        self._holders: dict[str, Holder] = {}
        self._frames: dict[str, bytes] = {}
        self._viewports: dict[str, str] = {}
        self._lock = threading.Lock()

    @contextmanager
    def viewer(self, run_id: str, owner: str) -> Iterator[Viewer]:
        entry = (asyncio.get_running_loop(), Viewer(owner))
        with self._lock:
            self._viewers.setdefault(run_id, set()).add(entry)
        try:
            if (viewport := self._viewports.get(run_id)) is not None:
                entry[1].text(viewport)
            if (frame := self._frames.get(run_id)) is not None:
                entry[1].frame(frame)
            yield entry[1]
        finally:
            with self._lock:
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
                self._frames.pop(run_id, None)
                self._viewports.pop(run_id, None)
            self.broadcast(run_id)

    def attached(self, run_id: str) -> bool:
        return run_id in self._runners

    def holder(self, run_id: str) -> Holder | None:
        return self._holders.get(run_id)

    def take(self, run_id: str, holder: Holder) -> bool:
        with self._lock:
            held = self._holders.get(run_id)
            if held is not None and held.owner != holder.owner:
                return False
            self._holders[run_id] = holder
            return held is None

    def hand_back(self, run_id: str, owner: str) -> bool:
        with self._lock:
            held = self._holders.get(run_id)
            if held is None or held.owner != owner:
                return False
            del self._holders[run_id]
            return True

    def state(self, run_id: str, owner: str) -> str:
        held = self._holders.get(run_id)
        return json.dumps(
            {
                "attached": self.attached(run_id),
                "held": held is not None,
                "user": held.who.name if held else None,
                "mine": held is not None and held.owner == owner,
            }
        )

    def _each(self, run_id: str) -> list[tuple[asyncio.AbstractEventLoop, Viewer]]:
        with self._lock:
            return list(self._viewers.get(run_id, set()))

    def broadcast(self, run_id: str) -> None:
        for loop, viewer in self._each(run_id):
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(viewer.text, self.state(run_id, viewer.owner))

    def publish_frame(self, run_id: str, data: bytes) -> None:
        self._frames[run_id] = data
        for loop, viewer in self._each(run_id):
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(viewer.frame, data)

    def publish_viewport(self, run_id: str, text: str) -> None:
        self._viewports[run_id] = text
        for loop, viewer in self._each(run_id):
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(viewer.text, text)

    def to_runner(self, run_id: str, frame: str) -> bool:
        entry = self._runners.get(run_id)
        if entry is None:
            return False
        loop, outbox = entry
        if not outbox.offer(frame):
            raise OutboxFull(run_id)
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(outbox.put, frame)
        return True
