import asyncio
import hashlib
import json
import os
import re
import sys
import time
from contextlib import asynccontextmanager, suppress

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Mount

from app import providers
from app.db import access_timeout, one
from app.errors import Error

MODEL = providers.PRIMARY
BODY_LIMIT = 32 * 1024 * 1024
MAX_TOKENS = 16000
REQUEST_HEADERS = ("anthropic-version", "anthropic-beta")
RESPONSE_HEADERS = ("content-type", "request-id", "retry-after", "x-should-retry")
STREAM_STATUSES = {"overloaded_error": 529, "rate_limit_error": 429, "authentication_error": 401,
                   "permission_error": 403, "invalid_request_error": 400}
SAVE_ATTEMPTS = 3
TOKEN = re.compile(r"Bearer ([A-Za-z0-9_-]{43})")
ERROR_TYPE = re.compile(r"[a-z_]{1,64}")


def refuse(status, kind, message):
    return JSONResponse({"type": "error", "error": {"type": kind, "message": message}}, status)


FORBIDDEN = ("permission_error", "Обращение запрещено.")


async def find_run(pool, header):
    token = TOKEN.fullmatch(header)
    if not token:
        return None
    async with access_timeout(), pool.connection() as conn:
        run = await one(conn, """
            SELECT a.id, a.kind, a.task_id, t.version, t.author_id, access.paid_operations_allowed() AS paid
            FROM qa.agent_runs a JOIN qa.tasks t ON t.id = a.task_id
            WHERE a.token_sha256 = %s AND a.status = 'running' AND a.provider = %s
              AND a.lease_until > clock_timestamp()
        """, (hashlib.sha256(token[1].encode()).hexdigest(), MODEL.provider))
    return run if run and run["paid"] else None


async def read_body(request):
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > BODY_LIMIT:
            return None
    return bytes(body)


def prepare(raw):
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(body, dict):
        return None
    limit = body.get("max_tokens")
    return body | {
        "model": MODEL.name,
        "max_tokens": min(limit, MAX_TOKENS) if type(limit) is int and limit > 0 else MAX_TOKENS,
    }


class Answer:
    def __init__(self):
        self.usage = {}
        self.status = None
        self.stream = False
        self.request_id = None
        self.error = None
        self.complete = False
        self.failure = "stream_interrupted"
        self.unsent = False
        self.buffer = b""

    def start(self, response):
        self.status = response.status_code
        self.stream = response.headers.get("content-type", "").startswith("text/event-stream")
        request_id = response.headers.get("request-id", "")
        self.request_id = request_id if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id) else None

    def feed(self, chunk):
        self.buffer += chunk
        if self.stream:
            *lines, self.buffer = self.buffer.split(b"\n")
            for line in lines:
                if line.startswith(b"data:"):
                    self.event(line[5:])

    def event(self, raw):
        with suppress(ValueError, RecursionError):
            event = json.loads(raw)
            if not isinstance(event, dict):
                return
            if event.get("type") == "message_start" and isinstance(event.get("message"), dict):
                self.add(event["message"].get("usage"))
            elif event.get("type") == "message_delta":
                self.add(event.get("usage"))
            elif event.get("type") == "message_stop":
                self.complete = True
            elif event.get("type") == "error":
                self.error = event.get("error")

    def add(self, usage):
        if isinstance(usage, dict):
            self.usage |= {key: value for key, value in usage.items() if value is not None}

    def finish(self):
        if self.stream:
            return
        body = None
        with suppress(ValueError, RecursionError):
            body = json.loads(self.buffer)
        body = body if isinstance(body, dict) else {}
        if self.status == 200:
            self.add(body.get("usage"))
            self.complete = body.get("type") == "message"
        else:
            self.error = body.get("error")

    def tokens(self):
        plain, output = providers.tokens(self.usage.get("input_tokens")), providers.tokens(self.usage.get("output_tokens"))
        cached = providers.tokens(self.usage.get("cache_read_input_tokens", 0))
        written = providers.tokens(self.usage.get("cache_creation_input_tokens", 0))
        details = self.usage.get("cache_creation")
        if isinstance(details, dict) and details.get("ephemeral_1h_input_tokens"):
            written = None
        total = plain + cached + written if None not in (plain, cached, written) else None
        return total, cached if total is not None else None, written, output if self.complete else None

    def result(self):
        if self.status == 200 and self.complete and not self.error:
            return "ok", None, None, self.tokens()
        error = self.error if isinstance(self.error, dict) else {}
        kind = error.get("type")
        kind = kind if isinstance(kind, str) and ERROR_TYPE.fullmatch(kind) else None
        if self.status is None or (self.status == 200 and not error):
            return "failed", self.failure, None, (0, 0, 0, 0) if self.unsent else self.tokens()
        status = self.status if self.status != 200 else STREAM_STATUSES.get(kind, 500)
        reason = providers.rejection(MODEL.provider, status, error)
        detail = f"HTTP {self.status}: {kind or 'без описания'}"
        if reason == "outcome_unknown":
            return "failed", "provider_error", detail, self.tokens()
        return "failed", reason, detail, (0, 0, 0, 0) if self.status != 200 else self.tokens()


async def save(pool, run, answer, seconds):
    state, reason, detail, (inputs, cached, written, outputs) = answer.result()
    params = (
        run["task_id"], run["version"], run["author_id"], run["kind"], run["id"], MODEL.provider, MODEL.name,
        providers.PRICE_VERSION, MODEL.input_price, MODEL.cached_price, MODEL.output_price,
        providers.CACHE_WRITE_PRICE, seconds, state, inputs, cached, written, outputs, answer.request_id,
        reason, detail,
    )
    for attempt in range(1, SAVE_ATTEMPTS + 1):
        try:
            async with pool.connection() as conn:
                await conn.execute("""
                    INSERT INTO qa.model_calls (
                        task_id, task_version, participant_id, purpose, agent_run_id, provider, model,
                        price_version, input_price, cached_price, output_price, cache_write_price, created_at,
                        state, finished_at, input_tokens, cached_tokens, cache_write_tokens, output_tokens,
                        request_id, reason, detail
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                              statement_timestamp() - make_interval(secs => %s), %s, statement_timestamp(),
                              %s, %s, %s, %s, %s, %s, %s)
                """, params)
            return
        except (psycopg.Error, PoolTimeout) as error:
            print(f"Обращение {run['id']} не записано, попытка {attempt}: {type(error).__name__}.", file=sys.stderr)
            await asyncio.sleep(1)


async def disconnected(receive):
    while (await receive())["type"] != "http.disconnect":
        pass


async def relay(client, request, answer, send):
    started = False
    try:
        response = await client.send(request, stream=True)
        try:
            answer.start(response)
            await send({"type": "http.response.start", "status": response.status_code, "headers": [
                (name.encode(), response.headers[name].encode()) for name in RESPONSE_HEADERS if name in response.headers
            ]})
            started = True
            async for chunk in response.aiter_bytes():
                answer.feed(chunk)
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            answer.finish()
        finally:
            await response.aclose()
    except httpx.HTTPError as error:
        answer.failure = "connection_failed"
        answer.unsent = isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))
        if started:
            raise
        body = refuse(502, "api_error", "Провайдер модели не ответил.")
        await send({"type": "http.response.start", "status": 502, "headers": body.raw_headers})
        await send({"type": "http.response.body", "body": body.body, "more_body": True})


async def messages(state, request, run, body):
    headers = {name: request.headers[name] for name in REQUEST_HEADERS if name in request.headers}
    url = providers.ENDPOINTS[MODEL.provider] + ("?beta=true" if request.url.query == "beta=true" else "")
    outgoing = state.client.build_request("POST", url, json=body, headers=headers | {
        "x-api-key": state.key, "accept-encoding": "identity",
    })
    answer, started = Answer(), time.monotonic()

    async def respond(scope, receive, send):
        stream = asyncio.create_task(relay(state.client, outgoing, answer, send))
        gone = asyncio.create_task(disconnected(receive))
        try:
            await asyncio.wait((stream, gone), return_when=asyncio.FIRST_COMPLETED)
        finally:
            stream.cancel()
            gone.cancel()
            results = await asyncio.gather(stream, gone, return_exceptions=True)
            await save(state.pool, run, answer, time.monotonic() - started)
        if stream.done() and isinstance(results[0], Exception):
            raise results[0]
        if not isinstance(results[0], BaseException):
            await send({"type": "http.response.body", "body": b""})

    return respond


async def handle(scope, receive, send):
    request = Request(scope, receive)
    state = request.app.state
    try:
        if (request.method, request.url.path) != ("POST", "/v1/messages"):
            response = refuse(403, *FORBIDDEN)
        elif not (run := await find_run(state.pool, request.headers.get("authorization", ""))):
            response = refuse(403, *FORBIDDEN)
        elif (raw := await read_body(request)) is None:
            response = refuse(413, "request_too_large", "Запрос больше 32 МиБ.")
        elif (body := prepare(raw)) is None:
            response = refuse(400, "invalid_request_error", "Тело запроса не является объектом JSON.")
        else:
            response = await messages(state, request, run, body)
    except (Error, PoolTimeout):
        response = refuse(503, "api_error", "Проверка доступа временно недоступна.")
    except ClientDisconnect:
        return
    await response(scope, receive, send)


def create_app(transport=None):
    key = MODEL.key(False)
    dsn = os.environ["DATABASE_URL"]

    @asynccontextmanager
    async def lifespan(app):
        async with (
            AsyncConnectionPool(dsn, min_size=1, max_size=4, timeout=5, open=False,
                                check=AsyncConnectionPool.check_connection,
                                kwargs={"autocommit": True, "row_factory": dict_row}) as pool,
            httpx.AsyncClient(transport=transport, trust_env=False,
                              timeout=httpx.Timeout(providers.TIMEOUT, connect=10)) as client,
        ):
            app.state.pool, app.state.client, app.state.key = pool, client, key
            yield

    return Starlette(routes=[Mount("/", app=handle)], lifespan=lifespan)
