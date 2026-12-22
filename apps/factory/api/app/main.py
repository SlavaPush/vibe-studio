import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Annotated, Any

from fastapi import BackgroundTasks, Depends, FastAPI, Header, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from app.artifacts import artifact_response
from app.config import Settings
from app.db import Database
from app.decisions import decide_release, decide_task
from app.errors import ErrorCode, FactoryError, error_response, install_error_handlers, not_found, paid_operations_stopped
from app.events import EventNotifier, EventStream, parse_last_event_id, stream_events
from app.github import github_client
from app.intake import UNAVAILABLE, IntakeFilter
from app.merge_queue import MergeQueue
from app.models_gateway import ModelsGateway
from app.prod_release import ProdReleases
from app.registry import Registry, access_unavailable
from app.release import ReleaseWorker
from app.release_config import ReleaseConfigError, prepare_prod, prepare_release
from app.runner import Checkpoints, Runner
from app.sandbox import Sandbox
from app.schemas import (
    SLOTS_TOTAL,
    CheckReport,
    Decision,
    FactorySessionRequest,
    MergeQueueState,
    Participant,
    ProdRelease,
    ProdReleaseRequest,
    ProdReleaseState,
    ReleaseCandidate,
    ReleaseDecisionRequest,
    ReleaseQueueState,
    Slots,
    Task,
    TaskCreate,
    TaskDecisionRequest,
)
from app.sessions import Session, SessionStore, client_address, unauthorized
from app.tasks import IntakeOutcome, TaskStore
from app.work_access import Verdict, WorkAccess
from app.workspace import Workspace

logger = logging.getLogger("factory")

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
ASSET_CACHE = "public, max-age=31536000, immutable"


class OriginGuard:
    def __init__(self, app: ASGIApp, hosts: tuple[str, ...], origins: tuple[str, ...]) -> None:
        self.app = app
        self.hosts = {host.lower() for host in hosts}
        self.origins = {origin.lower() for origin in origins}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            hosts = [host.lower() for host in headers.getlist("host")]
            origins = [origin.lower() for origin in headers.getlist("origin")]
            if len(hosts) != 1 or hosts[0] not in self.hosts or (
                scope["method"] in UNSAFE_METHODS and (len(origins) != 1 or origins[0] not in self.origins)
            ):
                response = error_response(
                    403, ErrorCode.forbidden_origin, "Запрос с недопустимого адреса отклонён."
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class AssetFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = ASSET_CACHE
        return response


def intake_permit(access: WorkAccess, session: Session) -> None:
    found = access.account(session.account_id, session.suspension_seq, paid=True)
    if found.verdict == Verdict.lost:
        raise unauthorized()
    if found.verdict == Verdict.paid_stopped:
        raise paid_operations_stopped()
    if found.verdict != Verdict.allowed:
        raise access_unavailable()


def install_web(app: FastAPI, dist: Path) -> None:
    index = (dist / "index.html").read_text(encoding="utf-8")
    root_files = {path.name for path in dist.iterdir() if path.is_file() and not path.is_symlink()} - {"index.html"}
    app.mount("/assets", AssetFiles(directory=dist / "assets"), name="assets")

    @app.exception_handler(404)
    async def web_page(request: Request, _: Exception) -> Response:
        path = request.url.path
        if request.method not in ("GET", "HEAD") or path == "/api" or path.startswith(("/api/", "/assets/")):
            return error_response(404, ErrorCode.not_found, "Объект не найден.")
        name = path.removeprefix("/")
        if name in root_files:
            return FileResponse(dist / name)
        return HTMLResponse(index, headers={"Cache-Control": "no-cache"})


def create_app(
    settings: Settings | None = None,
    *,
    gateway: ModelsGateway | None = None,
    workspace: bool = True,
    runner: bool = True,
    registry: Any = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    if workspace and not settings.target_repo_url:
        raise ValueError("TARGET_REPO_URL не задан: фабрике нужен репозиторий для рабочих копий задач.")
    db = Database(settings.database_url)
    db.init_schema()
    notifier = EventNotifier()
    registry = registry if registry is not None else Registry(settings.registry_url)
    access = WorkAccess(db, registry, settings.access_check_seconds)
    store = TaskStore(db, notifier.notify, settings.pr_review_calls, settings.rework_limit, access)
    sessions = SessionStore(db, settings, registry)
    models = gateway or ModelsGateway(settings)
    intake = IntakeFilter(models, settings)
    store.clear_reservations()
    store.promote_queue()
    factory_workspace = Workspace(settings, store) if workspace else None
    sandbox = Sandbox(settings, store, factory_workspace) if factory_workspace else None
    factory_runner = None
    if runner and factory_workspace is not None and sandbox is not None:
        factory_runner = Runner(settings, store, factory_workspace, sandbox, models, Checkpoints(settings.database_url))
    factory_release = None
    configuration_error = None
    if factory_runner is not None and factory_workspace is not None and sandbox is not None:
        try:
            checks, render = prepare_release(settings, factory_workspace)
        except ReleaseConfigError as error:
            configuration_error = str(error)
            logger.warning("Выпуск выключен. %s", configuration_error)
        else:
            github = github_client(
                settings.github_app_id,
                settings.github_app_installation_id,
                settings.github_app_private_key_path,
                settings.github_repo,
                base_url=settings.github_api_url,
            )
            prod_render, prod_error = None, None
            try:
                prod_render = prepare_prod(settings)
            except ReleaseConfigError as error:
                prod_error = str(error)
                logger.warning("Выпуск на prod выключен. %s", prod_error)
            factory_release = ReleaseWorker(
                settings, store, factory_workspace, github, checks,
                gateway=models, suite=sandbox, render=render, prod_render=prod_render, prod_error=prod_error,
            )
            factory_runner.materials.github = github
            factory_runner.materials.render = render
    if factory_workspace is not None:
        factory_workspace.recover()
    if factory_runner is not None:
        factory_runner.recover()
    if factory_release is not None and factory_workspace is not None:
        factory_workspace.submit(factory_release.start)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if factory_release is not None:
            factory_release.shutdown()
        if factory_runner is not None:
            factory_runner.shutdown()
        if factory_workspace is not None:
            factory_workspace.shutdown()
        sessions.registry.close()
        db.close()

    app = FastAPI(title="vibe-factory API", lifespan=lifespan)
    app.state.settings = settings
    app.state.store = store
    app.state.sessions = sessions
    app.state.notifier = notifier
    app.state.workspace = factory_workspace
    app.state.sandbox = sandbox
    app.state.runner = factory_runner
    app.state.release = factory_release
    install_error_handlers(app)
    app.add_middleware(OriginGuard, hosts=settings.allowed_hosts, origins=settings.allowed_origins)

    def current_session(request: Request) -> Session:
        return sessions.check(request.cookies.get(sessions.cookie))

    CurrentSession = Annotated[Session, Depends(current_session)]

    def current_participant(session: CurrentSession) -> Participant:
        return session.participant

    CurrentParticipant = Annotated[Participant, Depends(current_participant)]

    def event_stream(request: Request, task_id: str | None, after: int) -> EventStream:
        guard = sessions.guard(request.cookies.get(sessions.cookie))
        stream = stream_events(
            store,
            notifier,
            task_id=task_id,
            after=after,
            ping_seconds=settings.sse_ping_seconds,
            poll_seconds=settings.sse_poll_seconds,
            guard=guard,
        )
        return EventStream(stream, guard, settings.sse_check_seconds)

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/factory-session")
    def create_session(body: FactorySessionRequest, request: Request, response: Response) -> Participant:
        participant, token = sessions.login(
            body, client_address(request, settings), request.cookies.get(sessions.cookie)
        )
        response.set_cookie(
            sessions.cookie,
            token,
            max_age=settings.session_ttl_hours * 3600,
            path="/",
            secure=sessions.secure,
            httponly=True,
            samesite="lax",
        )
        return participant

    @app.delete("/api/factory-session", status_code=204)
    def delete_session(request: Request) -> Response:
        sessions.logout(request.cookies.get(sessions.cookie))
        response = Response(status_code=204)
        response.delete_cookie(sessions.cookie, path="/", secure=sessions.secure, httponly=True, samesite="lax")
        return response

    @app.get("/api/me")
    def me(participant: CurrentParticipant) -> Participant:
        return participant

    @app.get("/api/tasks")
    def list_tasks(_: CurrentParticipant) -> list[Task]:
        return store.list_tasks()

    @app.post("/api/tasks", status_code=201)
    def create_task(body: TaskCreate, session: CurrentSession, background: BackgroundTasks) -> Task:
        participant = session.participant
        permit = partial(intake_permit, store.access, session)
        permit()
        reservation = store.reserve_intake(participant.id, settings.tasks_per_hour)
        try:
            try:
                outcome = intake.run(body.text, permit)
            except FactoryError:
                raise
            except Exception:
                logger.exception("intake filter crashed")
                outcome = IntakeOutcome(accepted=False, reason=UNAVAILABLE)
            task = store.create_task(
                participant.id, body.text, outcome, reservation, suspension_seq=session.suspension_seq
            )
        except Exception:
            store.drop_reservation(reservation)
            raise
        try:
            intake.attach(outcome, store, task.id)
        except Exception:
            logger.exception("intake usage is not recorded")
        if outcome.accepted:
            background.add_task(store.promote_queue)
        return task

    @app.get("/api/tasks/{task_id}")
    def get_task(task_id: str, _: CurrentParticipant) -> Task:
        return store.get_task(task_id)

    @app.get("/api/tasks/{task_id}/events")
    async def task_events(
        task_id: str,
        request: Request,
        _: CurrentParticipant,
        last_event_id: Annotated[str | None, Header()] = None,
    ) -> EventStream:
        await asyncio.to_thread(store.get_task, task_id)
        return event_stream(request, task_id, parse_last_event_id(last_event_id) or 0)

    @app.get("/api/events")
    async def all_events(
        request: Request,
        _: CurrentParticipant,
        last_event_id: Annotated[str | None, Header()] = None,
    ) -> EventStream:
        after = parse_last_event_id(last_event_id)
        if after is None:
            after = await asyncio.to_thread(store.last_event_id)
        return event_stream(request, None, after)

    @app.get("/api/tasks/{task_id}/diff")
    def task_diff(task_id: str, _: CurrentParticipant) -> Response:
        task = store.get_task(task_id)
        if factory_workspace is None:
            raise not_found("Рабочая копия задачи не найдена.")
        return Response(factory_workspace.diff(task), media_type="text/plain; charset=utf-8")

    @app.get("/api/tasks/{task_id}/checks")
    def task_checks(task_id: str, _: CurrentParticipant) -> CheckReport:
        return store.latest_check_report(store.get_task(task_id))

    @app.get("/api/tasks/{task_id}/artifacts/{name:path}")
    def task_artifact(task_id: str, name: str, _: CurrentParticipant) -> FileResponse:
        store.get_task(task_id)
        return artifact_response(settings.artifacts_dir, task_id, name)

    @app.post("/api/tasks/{task_id}/decisions")
    def task_decision(task_id: str, body: TaskDecisionRequest, participant: CurrentParticipant) -> Decision:
        return decide_task(store, participant, task_id, body)

    @app.get("/api/releases")
    def list_releases(_: CurrentParticipant) -> list[ReleaseCandidate]:
        return store.list_releases()

    @app.post("/api/releases/{release_id}/decisions")
    def release_decision(
        release_id: str, body: ReleaseDecisionRequest, participant: CurrentParticipant
    ) -> Decision:
        if factory_release is not None:
            return factory_release.decide(participant, release_id, body)
        return decide_release(store, participant, release_id, body, configuration_error=configuration_error)

    @app.get("/api/release-queue")
    def release_queue(_: CurrentParticipant) -> ReleaseQueueState:
        with db.connection() as conn:
            state = store.queue_state(conn)
            blocked = store.load_candidate(conn, state["release_blocked_by"]) if state["release_blocked_by"] else None
        return ReleaseQueueState(
            configured=factory_release is not None and factory_release.queue.render is not None,
            configuration_error=configuration_error,
            active_release_id=state["active_release_id"],
            release_blocked_by=state["release_blocked_by"],
            blocked_reason=blocked.blocked_reason if blocked else None,
            published_sha=state["published_sha"],
        )

    prod = factory_release.prod if factory_release else ProdReleases(settings, store, error=configuration_error)

    @app.get("/api/prod-releases")
    def prod_releases(_: CurrentParticipant) -> ProdReleaseState:
        return prod.state()

    @app.post("/api/prod-releases")
    def release_prod(body: ProdReleaseRequest, participant: CurrentParticipant) -> ProdRelease:
        return prod.create(participant, body)

    @app.get("/api/merge-queue")
    def merge_queue(_: CurrentParticipant) -> MergeQueueState:
        with db.connection() as conn:
            return MergeQueue(store).state(conn)

    @app.get("/api/slots")
    def slots(_: CurrentParticipant) -> Slots:
        return Slots(used=store.slots_used(), total=SLOTS_TOTAL)

    if settings.web_dist_dir is not None:
        install_web(app, settings.web_dist_dir)

    return app
