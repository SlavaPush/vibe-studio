import asyncio
import threading
import time
from collections.abc import AsyncIterator

from fastapi.responses import StreamingResponse
from starlette.types import Send

from app.schemas import TaskEvent
from app.sessions import StreamGuard
from app.tasks import TaskStore

BATCH = 100
CHECK_LIMIT = 2.0
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


class StreamClosed(Exception):
    pass


class EventNotifier:
    def __init__(self) -> None:
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._lock = threading.Lock()

    def subscribe(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Event]:
        waiter = (asyncio.get_running_loop(), asyncio.Event())
        with self._lock:
            self._waiters.add(waiter)
        return waiter

    def unsubscribe(self, waiter: tuple[asyncio.AbstractEventLoop, asyncio.Event]) -> None:
        with self._lock:
            self._waiters.discard(waiter)

    def notify(self) -> None:
        with self._lock:
            waiters = list(self._waiters)
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass


def format_event(event: TaskEvent) -> str:
    return f"event: task_event\nid: {event.event_id}\ndata: {event.model_dump_json()}\n\n"


def parse_last_event_id(value: str | None) -> int | None:
    if value is None or not value.strip().isdigit():
        return None
    return int(value.strip())


class EventStream(StreamingResponse):
    def __init__(
        self, content: AsyncIterator[str], guard: StreamGuard, check_seconds: float, check_limit: float = CHECK_LIMIT
    ) -> None:
        super().__init__(content, media_type="text/event-stream", headers=SSE_HEADERS)
        self.guard = guard
        self.check_seconds = check_seconds
        self.check_limit = check_limit

    async def watch(self) -> None:
        deadline = time.monotonic()
        while True:
            deadline += self.check_seconds
            await asyncio.sleep(max(0.0, deadline - time.monotonic()))
            try:
                active = await asyncio.wait_for(asyncio.to_thread(self.guard.recheck), self.check_limit)
            except TimeoutError:
                active = False
            if not active:
                self.guard.closed = True
                raise StreamClosed

    async def stream_response(self, send: Send) -> None:
        try:
            async with asyncio.TaskGroup() as group:
                watcher = group.create_task(self.watch())
                await super().stream_response(send)
                watcher.cancel()
        except* StreamClosed:
            await send({"type": "http.response.body", "body": b"", "more_body": False})


async def stream_events(
    store: TaskStore,
    notifier: EventNotifier,
    *,
    task_id: str | None,
    after: int,
    ping_seconds: float,
    poll_seconds: float,
    guard: StreamGuard,
) -> AsyncIterator[str]:
    waiter = notifier.subscribe()
    cursor = after
    next_ping = time.monotonic() + ping_seconds
    try:
        yield ": ping\n\n"
        while not guard.closed:
            waiter[1].clear()
            events = await asyncio.to_thread(store.events_after, task_id, cursor, BATCH)
            if events and not await asyncio.to_thread(guard.ready):
                return
            for event in events:
                if guard.closed:
                    return
                cursor = event.event_id
                yield format_event(event)
            if time.monotonic() >= next_ping:
                next_ping = time.monotonic() + ping_seconds
                yield ": ping\n\n"
            if len(events) == BATCH:
                continue
            timeout = max(0.0, min(poll_seconds, next_ping - time.monotonic()))
            try:
                await asyncio.wait_for(waiter[1].wait(), timeout)
            except TimeoutError:
                pass
    finally:
        notifier.unsubscribe(waiter)
