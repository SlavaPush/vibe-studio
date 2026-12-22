import asyncio
import re
import time

import psycopg
from fastapi import Request
from fastapi.responses import StreamingResponse

from app import auth, queries
from app.db import many, one
from app.errors import Error
from app.schemas import Event

PING_SECONDS = 15
CHECK_SECONDS = 5


async def watch_session(request):
    deadline = time.monotonic()
    while True:
        deadline += CHECK_SECONDS
        await asyncio.sleep(max(0, deadline - time.monotonic()))
        await auth.session(request)


async def messages(request, task_id, cursor):
    ping = time.monotonic() + PING_SECONDS
    while True:
        async with request.app.state.pool.connection() as conn:
            rows = await many(conn, """
                SELECT * FROM qa.events WHERE event_id > %s AND (%s::text IS NULL OR task_id = %s)
                ORDER BY event_id LIMIT 100
            """, (cursor, task_id, task_id))
        if rows:
            await auth.session(request)
            batch = []
            for row in rows:
                event = Event(**row)
                cursor = event.event_id
                batch.append(f"id: {cursor}\nevent: qa_event\ndata: {event.model_dump_json()}\n\n")
            yield "".join(batch)
        if time.monotonic() >= ping:
            yield ": ping\n\n"
            ping += PING_SECONDS
        if len(rows) < 100:
            await asyncio.sleep(0.25)


class EventStream(StreamingResponse):
    def __init__(self, request, task_id, cursor):
        super().__init__(
            messages(request, task_id, cursor), media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )
        self.request = request

    async def stream_response(self, send):
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(watch_session(self.request))
                await super().stream_response(send)
        except* (Error, psycopg.Error, TimeoutError):
            await send({"type": "http.response.body", "body": b"", "more_body": False})


async def stream(request: Request, task_id=None):
    headers = request.headers.getlist("last-event-id")
    value = headers[0] if headers else request.query_params.get("after", "0")
    if len(headers) > 1 or not re.fullmatch("[0-9]+", value):
        raise Error("validation_error")
    async with request.app.state.pool.connection() as conn:
        if task_id:
            await queries.task(conn, task_id)
        row = await one(conn, "SELECT coalesce(max(event_id), 0) AS last FROM qa.events")
    value = value.lstrip("0") or "0"
    if len(value) > 19 or int(value) > row["last"]:
        raise Error("cursor_invalid")
    return EventStream(request, task_id, int(value))
