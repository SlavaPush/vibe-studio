import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import psycopg
from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import TypeAdapter
from starlette.datastructures import Headers, MutableHeaders

from access import passwords
from apps.qa.runner import attempt, files
from app import actions, auth, events, queries, schemas
from app.db import many, one
from app.errors import Error


class OriginGuard:
    def __init__(self, app, origin):
        self.app = app
        self.origin = origin
        self.host = urlsplit(origin).netloc.lower()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        if len(hosts) != 1 or hosts[0].lower() != self.host or (
            scope["method"] not in ("GET", "HEAD", "OPTIONS") and headers.getlist("origin") != [self.origin]
        ):
            return await Error("forbidden_origin").response()(scope, receive, send)

        async def no_store(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, no_store)


async def check_request(request: Request):
    route = request.scope["route"].path
    if route != "/api/session":
        request.state.user = await auth.session(request)
    allowed = set()
    if request.method == "GET":
        if route == "/api/runs":
            allowed = {"task_id", "commit_sha"}
        elif route.endswith("/events"):
            allowed = {"after"}
    params = request.query_params
    if set(params) - allowed or len(params.multi_items()) != len(params):
        raise Error("validation_error")
    if request.method != "POST" and await request.body():
        raise Error("validation_error")


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Error("validation_error")
    return result


def payload(model):
    adapter = TypeAdapter(model)

    async def parse(request: Request):
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            raise Error("validation_error")
        try:
            data = json.loads((await request.body()).decode("utf-8"), object_pairs_hook=unique_fields)
            body = adapter.validate_python(data)
        except (ValueError, RecursionError):
            raise Error("validation_error") from None
        return body

    return Depends(parse)


@asynccontextmanager
async def lifespan(app):
    state = app.state
    state.limiter = auth.LoginLimiter()
    state.slots = asyncio.Semaphore(2)
    state.dummy_hash = passwords.hash_password(passwords.generate_password())
    async with AsyncConnectionPool(
        os.environ["DATABASE_URL"], open=False, min_size=1, max_size=5, timeout=2,
        kwargs={"row_factory": dict_row, "autocommit": True, "options": "-c timezone=UTC -c statement_timeout=2000"},
    ) as pool:
        state.pool = pool
        yield


def create_app():
    origin = os.environ["QA_ORIGIN"]
    url = urlsplit(origin)
    if url.scheme not in ("http", "https") or not url.hostname or url.username or origin != f"{url.scheme}://{url.netloc}":
        raise ValueError("Неверный адрес панели QA Studio.")
    if os.environ.get("QA_MODEL_MODE", "mock") not in actions.MODES:
        raise ValueError("QA_MODEL_MODE должен быть mock или live.")
    app = FastAPI(
        lifespan=lifespan, openapi_url=None, redirect_slashes=False, dependencies=[Depends(check_request)],
    )
    app.state.secure = url.scheme == "https"
    app.state.cookie = "__Host-vibe_session" if app.state.secure else "vibe_session"
    app.add_middleware(OriginGuard, origin=origin)

    @app.exception_handler(Error)
    async def failure(request, exc):
        return exc.response()

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return Error("validation_error").response()

    @app.exception_handler(404)
    @app.exception_handler(405)
    async def missing(request, exc):
        return Error("not_found").response()

    @app.exception_handler(psycopg.OperationalError)
    async def unavailable(request, exc):
        return Error("access_unavailable").response()

    @app.exception_handler(Exception)
    async def unexpected(request, exc):
        error = Error("internal_error")
        logging.getLogger("uvicorn.error").error("Ошибка операции %s (%s)", error.operation_id, type(exc).__name__)
        return error.response()

    @app.post("/api/session")
    async def login(request: Request, response: Response, body=payload(schemas.Login)) -> schemas.Participant:
        return await auth.login(request, response, body)

    @app.delete("/api/session", status_code=204)
    async def logout(request: Request):
        return await auth.logout(request)

    @app.get("/api/me")
    async def me(request: Request) -> schemas.Participant:
        return request.state.user.participant

    @app.get("/api/overview")
    async def overview(request: Request) -> schemas.Overview:
        async with app.state.pool.connection() as conn:
            return await queries.overview(conn, request.state.user.actor.id)

    @app.get("/api/tasks")
    async def tasks() -> list[schemas.Task]:
        async with app.state.pool.connection() as conn:
            return await queries.tasks(conn)

    @app.get("/api/tasks/{id}")
    async def task(id: schemas.TaskId) -> schemas.Task:
        async with app.state.pool.connection() as conn:
            return await queries.task(conn, id)

    @app.get("/api/tasks/{id}/plans")
    async def plans(id: schemas.TaskId) -> list[schemas.Plan]:
        async with app.state.pool.connection() as conn:
            await queries.task(conn, id)
            return await many(conn, "SELECT * FROM qa.plans WHERE task_id = %s ORDER BY version", (id,))

    @app.get("/api/tasks/{id}/tests")
    async def tests(id: schemas.TaskId) -> list[schemas.Test]:
        async with app.state.pool.connection() as conn:
            await queries.task(conn, id)
            rows = await many(conn, f"""
                SELECT {queries.TEST_COLUMNS} FROM qa.tests WHERE task_id = %s ORDER BY created_at, id
            """, (id,))
        return [queries.public_test(row) for row in rows]

    @app.get("/api/tasks/{id}/agent-runs")
    async def agent_runs(id: schemas.TaskId) -> list[schemas.AgentRun]:
        async with app.state.pool.connection() as conn:
            await queries.task(conn, id)
            return await queries.agent_runs(conn, id)

    @app.get("/api/tests/{id}/file")
    async def test_file(id: schemas.TestId):
        async with app.state.pool.connection() as conn:
            test = await one(conn, "SELECT path, file_sha256, content FROM qa.tests WHERE id = %s", (id,))
        if not test:
            raise Error("not_found")
        data = test["content"]
        try:
            if data is None or files.digest(data) != test["file_sha256"]:
                raise files.Refused("unsafe")
            data.decode("utf-8")
            files.scan(data)
        except (files.Refused, UnicodeDecodeError):
            raise Error("file_withheld") from None
        name = test["path"].rpartition("/")[2]
        return Response(data, media_type="text/plain; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; sandbox",
            "Cross-Origin-Resource-Policy": "same-origin",
        })

    @app.get("/api/runs")
    async def runs(task_id: schemas.TaskId | None = None, commit_sha: schemas.Sha | None = None) -> list[schemas.Run]:
        async with app.state.pool.connection() as conn:
            return await queries.runs(conn, task_id, commit_sha)

    @app.get("/api/runs/{id}")
    async def run(id: schemas.RunId) -> schemas.Run:
        async with app.state.pool.connection() as conn:
            return await queries.run(conn, id)

    @app.get("/api/runs/{id}/report")
    async def report(id: schemas.RunId) -> schemas.Report:
        async with app.state.pool.connection() as conn:
            return await queries.report(conn, id)

    @app.get("/api/runs/{id}/files/{file_id}")
    async def evidence(id: schemas.RunId, file_id: schemas.FileId):
        async with app.state.pool.connection() as conn:
            file = await queries.evidence(conn, id, file_id)
            try:
                data = await asyncio.to_thread(files.verified, attempt.ATTEMPTS, file)
            except files.Refused as exc:
                await conn.execute("SELECT qa.hide_evidence(%s, %s)", (file_id, str(exc)))
                raise Error("file_withheld") from None
            await queries.evidence(conn, id, file_id)
        kind = file["kind"]
        ext = {"attempt": "json", "report": "json", "screenshot": "png", "trace": "zip", "video": "webm"}[kind]
        return Response(data, media_type=files.TYPES[kind], headers={
            "Content-Disposition": f'attachment; filename="{kind}.{ext}"',
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; sandbox",
            "Cross-Origin-Resource-Policy": "same-origin",
        })

    @app.get("/api/runs/{id}/publication-preview")
    async def preview(id: schemas.RunId) -> schemas.Preview:
        async with app.state.pool.connection() as conn:
            return await queries.preview(conn, id)

    @app.get("/api/tasks/{id}/publications")
    async def publications(id: schemas.TaskId) -> list[schemas.Publication]:
        async with app.state.pool.connection() as conn:
            await queries.task(conn, id)
            return await queries.publications(conn, id)

    @app.get("/api/publications/{id}")
    async def publication(id: schemas.PublicationId) -> schemas.Publication:
        async with app.state.pool.connection() as conn:
            return await queries.publication(conn, id)

    @app.post("/api/tasks", status_code=201)
    async def create_task(request: Request, body=payload(schemas.CreateTask)):
        return await actions.perform(request, body, actions.create_task)

    @app.post("/api/tasks/{id}/decisions")
    async def decide_task(request: Request, id: schemas.TaskId, body=payload(schemas.TaskDecision)):
        return await actions.perform(request, body, actions.decide_task)

    @app.post("/api/runs/{id}/repeat", status_code=201)
    async def repeat_run(request: Request, id: schemas.RunId, body=payload(schemas.RepeatRun)):
        return await actions.perform(request, body, actions.repeat_run)

    @app.post("/api/runs/{id}/cancel")
    async def cancel_run(request: Request, id: schemas.RunId, body=payload(schemas.CancelRun)):
        return await actions.perform(request, body, actions.cancel_run)

    @app.post("/api/runs/{id}/publications", status_code=201)
    async def confirm_publication(request: Request, id: schemas.RunId, body=payload(schemas.ConfirmPublication)):
        return await actions.perform(request, body, actions.confirm_publication)

    @app.post("/api/publications/{id}/retry")
    async def retry_publication(request: Request, id: schemas.PublicationId, body=payload(schemas.RetryPublication)):
        return await actions.perform(request, body, actions.retry_publication)

    @app.get("/api/events")
    async def all_events(request: Request):
        return await events.stream(request)

    @app.get("/api/tasks/{id}/events")
    async def task_events(request: Request, id: schemas.TaskId):
        return await events.stream(request, id)

    return app
