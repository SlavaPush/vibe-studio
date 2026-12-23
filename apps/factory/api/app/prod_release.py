import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from pydantic import BaseModel

from app.config import Settings
from app.db import Connection, from_text, to_text, utcnow
from app.decisions import insert_decision, replay, request_hash, version_mismatch
from app.errors import FactoryError
from app.operations import Operation, OpStatus
from app.permissions import not_allowed, require_admin
from app.registry import StageRefused, access_unavailable
from app.release_queue import CLOCK_SKEW, ReleaseQueue, check_version, commit_of, created_of
from app.render import FAILED, LIVE, RenderClient, RenderError, RenderUnavailable, is_terminal
from app.schemas import (
    DeployResult,
    Participant,
    ProdDecision,
    ProdRelease,
    ProdReleaseRequest,
    ProdReleaseState,
    ProdReleaseStatus,
    ProdUnavailableCode,
    ReleaseCandidate,
    ReleaseKind,
    ReleaseStatus,
    RollbackResult,
    TaskEventType,
)
from app.service_check import ServiceCheck
from app.tasks import SIGNAL_DECISION_RECORDED, TaskStore, candidate_from_row, new_id

logger = logging.getLogger("factory.release")

P = ProdReleaseStatus
C = ProdUnavailableCode
PROD_OPERATION = "prod_release"
PROD = "prod"
PROD_DEPLOY = "prod_deploy"
PROD_ROLLBACK = "prod_rollback"
ACTIVE = (P.deploying, P.verifying, P.rolling_back)
SELECT = (
    "SELECT r.*, d.participant_id, p.display_name AS participant_name FROM prod_releases r "
    "JOIN decisions d ON d.id = r.decision_id JOIN participants p ON p.id = d.participant_id"
)


class Problem(NamedTuple):
    code: ProdUnavailableCode
    text: str


def prod_from_row(row: dict[str, Any]) -> ProdRelease:
    fields = {name: row[name] for name in ProdRelease.model_fields}
    for name in ("deploy", "verify", "rollback"):
        fields[name] = json.loads(row[name]) if row[name] else None
    fields["created_at"] = from_text(row["created_at"])
    fields["finished_at"] = from_text(row["finished_at"]) if row["finished_at"] else None
    return ProdRelease(**fields)


class ProdReleases:
    def __init__(
        self, settings: Settings, store: TaskStore, queue: ReleaseQueue | None = None,
        render: RenderClient | None = None, error: str | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.queue = queue
        self.render = render
        self.error = None if render else error or "Исполнитель выпуска не запущен."
        self.url = settings.prod_service_url.rstrip("/")
        self.service = ServiceCheck(queue.service.http, self.url) if queue else None

    def _registry(self) -> Any:
        registry = self.store.access.registry
        if registry is None:
            raise access_unavailable()
        return registry

    def _load(self, conn: Connection, release_id: str) -> ProdRelease:
        return prod_from_row(conn.fetchone(f"{SELECT} WHERE r.id = :id", {"id": release_id}))

    def _active(self, conn: Connection) -> ProdRelease | None:
        names = {f"s{index}": status.value for index, status in enumerate(ACTIVE)}
        row = conn.fetchone(f"{SELECT} WHERE r.status IN ({', '.join(':' + name for name in names)})", names)
        return prod_from_row(row) if row else None

    def _published(self, conn: Connection) -> ReleaseCandidate | None:
        row = conn.fetchone("SELECT * FROM release_candidates WHERE is_published = :yes", {"yes": True})
        return candidate_from_row(row) if row else None

    def _version(self) -> tuple[str | None, Problem | None]:
        if self.render is None:
            return None, Problem(C.not_configured, f"Выпуск на prod не настроен. {self.error}")
        try:
            current = self._registry().current(PROD)
        except FactoryError:
            return None, Problem(C.registry_unavailable, "Реестр сред недоступен.")
        if current is None:
            return None, Problem(
                C.prod_not_registered,
                "Версия prod не зарегистрирована в реестре сред. Первую версию регистрирует владелец.",
            )
        if current["url"] != self.url:
            return None, Problem(
                C.prod_url_mismatch, "Адрес prod в реестре сред не совпадает с FACTORY_PROD_SERVICE_URL."
            )
        return current["commit_sha"], None

    def _registered(self) -> tuple[str | None, str | None]:
        try:
            stage, prod = (self._registry().current(name) for name in ("stage", PROD))
        except FactoryError:
            return None, None
        return stage and stage["commit_sha"], prod and prod["commit_sha"]

    def _unavailable(self, conn: Connection, stage: ReleaseCandidate | None) -> Problem | None:
        if self._active(conn) is not None:
            return Problem(C.prod_release_active, "Выпуск на prod уже выполняется.")
        waiting = conn.fetchone(
            "SELECT id FROM release_candidates WHERE kind = :kind AND status = :status LIMIT 1",
            {"kind": ReleaseKind.rollback.value, "status": ReleaseStatus.pending.value},
        )
        if self.queue.busy_in(conn) or waiting is not None:
            return Problem(C.stage_release_active, "Выпуск или откат stage ещё не завершён.")
        if self.store.queue_state(conn)["release_blocked_by"]:
            return Problem(C.stage_release_blocked, "Выпуск stage заблокирован до исправления.")
        last = conn.fetchone(
            "SELECT id FROM release_candidates WHERE status IN (:released, :failed, :rolled_back) "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            {name: ReleaseStatus[name].value for name in ("released", "failed", "rolled_back")},
        )
        if stage is None or stage.id != last["id"] or stage.verify is None or not stage.verify.ok:
            return Problem(C.stage_not_verified, "Последний выпуск stage не подтверждён проверкой фабрики.")
        return None

    def state(self) -> ProdReleaseState:
        prod_sha, problem = self._version()
        live_sha = None
        with self.store.db.connection() as conn:
            stage = self._published(conn)
            problem = problem or self._unavailable(conn, stage)
            rows = conn.fetchall(f"{SELECT} ORDER BY r.created_at DESC, r.id DESC")
            published_sha = self.store.queue_state(conn)["published_sha"]
        stage_sha = stage.commit_sha if stage else published_sha
        if self.render is None:
            stage_sha, prod_sha = self._registered()
        if problem is None:
            _, live_sha, problem = self._inspect(stage.commit_sha, prod_sha)
        return ProdReleaseState(
            configured=self.render is not None,
            configuration_error=self.error,
            stage_sha=stage_sha,
            stage_release_id=stage.id if stage and stage.commit_sha == stage_sha else None,
            prod_sha=prod_sha,
            live_sha=live_sha,
            can_release=problem is None,
            unavailable_code=problem and problem.code,
            unavailable_reason=problem and problem.text,
            releases=[prod_from_row(row) for row in rows],
        )

    def _left_by_factory(self, deploy: dict[str, Any]) -> bool:
        with self.store.db.connection() as conn:
            rows = conn.fetchall(f"{SELECT} WHERE r.status = :stopped", {"stopped": P.stopped.value})
        return deploy.get("id") in self._deploy_ids(rows)

    def _inspect(self, stage_sha: str, sha: str) -> tuple[str | None, str | None, Problem | None]:
        try:
            deploys = self.render.list_deploys()
        except (RenderError, RenderUnavailable):
            return None, None, Problem(C.render_unavailable, "Render недоступен: состояние prod не проверено.")
        live = next((deploy for deploy in deploys if deploy.get("status") == LIVE), None)
        live_sha = commit_of(live)
        running = next((deploy for deploy in deploys if not is_terminal(deploy.get("status"))), None)
        if running is not None:
            return None, live_sha, Problem(
                C.render_deploy_active,
                f"В Render выполняется деплой prod {running.get('id')} ({running.get('status')}). Повторите позже.",
            )
        if live is None:
            return None, None, Problem(C.live_deploy_not_found, "Рабочий деплой prod не найден в Render.")
        if live_sha != sha and not self._left_by_factory(live):
            return None, live_sha, Problem(
                C.prod_version_mismatch,
                f"На prod работает версия {(live_sha or 'без SHA')[:7]}, а в реестре сред записана {sha[:7]}. "
                "Владелец регистрирует рабочую версию в реестре или возвращает прежнюю в Render.",
            )
        if live_sha == sha == stage_sha:
            return None, live_sha, Problem(C.already_released, "Версия stage уже работает на prod.")
        found = [
            deploy for deploy in deploys
            if commit_of(deploy) == sha and deploy.get("status") in (LIVE, "deactivated")
        ]
        if not found:
            return None, live_sha, Problem(
                C.rollback_deploy_not_found,
                f"Деплой текущей версии prod {sha[:7]} не найден в Render: откат был бы невозможен.",
            )
        return str(max(found, key=created_of)["id"]), live_sha, None

    def _target(self, stage_sha: str, sha: str) -> str:
        target, _, problem = self._inspect(stage_sha, sha)
        if problem is not None:
            raise not_allowed(problem.text)
        return target

    def _replay(
        self, conn: Connection, participant: Participant, request: ProdReleaseRequest, body_hash: str
    ) -> ProdRelease | None:
        decision = replay(conn, participant.id, request.idempotency_key, PROD_OPERATION, PROD, body_hash)
        if decision is None:
            return None
        row = conn.fetchone("SELECT id FROM prod_releases WHERE decision_id = :id", {"id": decision.decision_id})
        return self._load(conn, row["id"])

    def _allow(self, conn: Connection, request: ProdReleaseRequest) -> ReleaseCandidate:
        stage = self._published(conn)
        if stage is not None and stage.commit_sha != request.commit_sha:
            raise version_mismatch(
                f"На stage теперь версия {stage.commit_sha[:7]}, а подтверждена {request.commit_sha[:7]}. "
                "Проверьте новую версию и подтвердите выпуск заново."
            )
        problem = self._unavailable(conn, stage)
        if problem is not None:
            raise not_allowed(problem.text)
        return stage

    def create(self, participant: Participant, request: ProdReleaseRequest) -> ProdRelease:
        body_hash = request_hash(request)
        with self.store.db.connection() as conn:
            previous = self._replay(conn, participant, request, body_hash)
        if previous is not None:
            return previous
        require_admin(participant)
        prod_sha, problem = self._version()
        if problem is not None:
            raise not_allowed(problem.text)
        with self.store.db.connection() as conn:
            self._allow(conn, request)
        self._target(request.commit_sha, prod_sha)
        with self.store.db.locked_transaction() as conn:
            previous = self._replay(conn, participant, request, body_hash)
            if previous is not None:
                return previous
            stage = self._allow(conn, request)
            decision = insert_decision(
                conn, participant=participant, operation=PROD_OPERATION, object_id=PROD, body_hash=body_hash,
                decision=ProdDecision.release_prod.value, expected_version=1, key=request.idempotency_key,
            )
            release_id = new_id("rel")
            conn.execute(
                "INSERT INTO prod_releases (id, stage_release_id, task_id, decision_id, status, commit_sha, created_at) "
                "VALUES (:id, :stage, :task, :decision, :status, :sha, :now)",
                {
                    "id": release_id, "stage": stage.id, "task": stage.task_id, "decision": decision.decision_id,
                    "status": P.deploying.value, "sha": stage.commit_sha, "now": to_text(utcnow()),
                },
            )
            release = self._load(conn, release_id)
            self._event(conn, release)
            self.store.signal(conn, SIGNAL_DECISION_RECORDED, stage.task_id)
        return release

    def _event(self, conn: Connection, release: ProdRelease) -> None:
        self.store.record_event(
            conn, release.task_id, TaskEventType.prod_status,
            {
                "release_id": release.stage_release_id, "prod_release_id": release.id,
                "commit_sha": release.commit_sha, "status": release.status.value, "reason": release.reason,
            },
        )

    def _save_in(self, conn: Connection, release: ProdRelease, **fields: Any) -> None:
        values = {
            name: value.model_dump_json() if isinstance(value, BaseModel) else value for name, value in fields.items()
        }
        assignments = ", ".join(f"{name} = :{name}" for name in values)
        conn.execute(f"UPDATE prod_releases SET {assignments} WHERE id = :id", values | {"id": release.id})
        self._event(conn, self._load(conn, release.id))

    def _save(self, release: ProdRelease, **fields: Any) -> None:
        with self.store.db.locked_transaction() as conn:
            self._save_in(conn, release, **fields)

    def _close_in(
        self, conn: Connection, release: ProdRelease, status: ProdReleaseStatus, reason: str | None, **fields: Any
    ) -> None:
        self._save_in(
            conn, release, status=status.value, reason=reason, finished_at=to_text(self.queue.clock()), **fields
        )

    def _close(self, release: ProdRelease, status: ProdReleaseStatus, reason: str | None, **fields: Any) -> bool:
        with self.store.db.locked_transaction() as conn:
            self._close_in(conn, release, status, reason, **fields)
        return False

    def step(self) -> bool:
        if self.render is None:
            return False
        with self.store.db.connection() as conn:
            release = self._active(conn)
        if release is None:
            return False
        try:
            return self._advance(release)
        except (RenderError, RenderUnavailable) as error:
            self._wait(release, error)
            return False

    def _waiting_since(self, release: ProdRelease) -> datetime | None:
        with self.store.db.connection() as conn:
            row = conn.fetchone("SELECT waiting_since FROM prod_releases WHERE id = :id", {"id": release.id})
        return from_text(row["waiting_since"]) if row["waiting_since"] else None

    def _wait(self, release: ProdRelease, error: RenderError | RenderUnavailable) -> None:
        now, since = self.queue.clock(), self._waiting_since(release)
        detail = f"HTTP {error.status}" if isinstance(error, RenderError) else "нет ответа"
        reason = f"Render не сообщает состояние prod: {detail}."
        logger.warning("prod release %s waits: %s", release.id, error)
        if since is None:
            self._save(release, waiting_since=to_text(now), reason=reason)
        elif now - since > timedelta(minutes=self.settings.reconcile_timeout_minutes):
            reason += " Время ожидания истекло, проверьте prod в Render."
            kind = PROD_ROLLBACK if release.status == P.rolling_back else PROD_DEPLOY
            operation = self.queue.ops.find(f"{kind}:{release.id}")
            if operation.status == OpStatus.started:
                self._unknown(release, operation, reason)
            else:
                self._close(release, P.stopped, reason)
        elif release.reason != reason:
            self._save(release, reason=reason)

    def _answered(self, release: ProdRelease) -> None:
        if self._waiting_since(release) is not None:
            self._save(release, waiting_since=None, reason=None)

    def _advance(self, release: ProdRelease) -> bool:
        if release.status == P.deploying:
            return self._start(release) if release.deploy is None else self._poll(release)
        if release.status == P.verifying:
            return self._verify(release)
        if release.rollback.render_deploy_id is None:
            return self._reconcile(release, self.queue.ops.find(f"{PROD_ROLLBACK}:{release.id}"))
        return self._poll_rollback(release)

    def _start(self, release: ProdRelease) -> bool:
        operation = self.queue.ops.find(f"{PROD_DEPLOY}:{release.id}")
        if operation is not None:
            return self._reconcile(release, operation)
        sha, problem = self._version()
        try:
            if problem is not None:
                raise not_allowed(problem.text)
            target = self._target(release.commit_sha, sha)
        except FactoryError as error:
            return self._close(release, P.failed, f"Деплой не начат. {error.message}")
        with self.store.db.locked_transaction() as conn:
            self._save_in(conn, release, previous_sha=sha, previous_deploy_id=target)
            operation, _ = self.queue.ops.begin_in(
                conn, PROD_DEPLOY, f"{PROD_DEPLOY}:{release.id}", release.task_id, release.id
            )
        return self._send(release, operation, lambda: self.render.deploy(release.commit_sha))

    def _send(self, release: ProdRelease, operation: Operation, request: Callable[[], dict[str, Any]]) -> bool:
        try:
            deploy = request()
        except RenderUnavailable as error:
            logger.warning("render request of %s is not answered: %s", release.id, error)
            return False
        except RenderError as error:
            if error.status >= 500:
                logger.warning("render request of %s failed: %s", release.id, error)
                return False
            with self.store.db.locked_transaction() as conn:
                self.queue.ops.finish(conn, operation, OpStatus.failed, detail=f"HTTP {error.status}")
                if operation.kind == PROD_DEPLOY:
                    self._close_in(conn, release, P.failed, f"Render отклонил запрос деплоя: HTTP {error.status}.")
                else:
                    self._close_in(conn, release, P.stopped, f"Render отклонил откат: HTTP {error.status}.")
            return False
        if not isinstance(deploy.get("id"), str):
            return False
        return self._accept(release, operation, deploy)

    def _accept(self, release: ProdRelease, operation: Operation, deploy: dict[str, Any]) -> bool:
        deploy_id, status = str(deploy["id"]), str(deploy.get("status"))
        with self.store.db.locked_transaction() as conn:
            self.queue.ops.finish(conn, operation, OpStatus.succeeded, external_ref=deploy_id)
            if operation.kind == PROD_DEPLOY:
                result = DeployResult(
                    render_deploy_id=deploy_id, render_status=status, started_at=self.queue.clock(),
                    finished_at=None, published_sha=None, error=None,
                )
                self._save_in(conn, release, deploy=result)
            else:
                rollback = self._load(conn, release.id).rollback
                rollback = rollback.model_copy(update={"render_deploy_id": deploy_id, "render_status": status})
                self._save_in(conn, release, rollback=rollback)
        return True

    def _deploy_ids(self, rows: list[dict[str, Any]]) -> set[str]:
        releases = [prod_from_row(row) for row in rows]
        results = [result for release in releases for result in (release.deploy, release.rollback) if result]
        return {result.render_deploy_id for result in results if result.render_deploy_id}

    def _known(self) -> set[str]:
        with self.store.db.connection() as conn:
            return self._deploy_ids(conn.fetchall(SELECT))

    def _reconcile(self, release: ProdRelease, operation: Operation) -> bool:
        back = operation.kind == PROD_ROLLBACK
        action = "отката" if back else "деплоя"
        target = release.previous_sha if back else release.commit_sha
        deploys = self.render.list_deploys()
        self._answered(release)
        known = self._known()
        found = [
            deploy for deploy in deploys
            if commit_of(deploy) == target
            and created_of(deploy) >= operation.started_at - CLOCK_SKEW
            and (deploy.get("trigger") == "rollback") == back
            and deploy.get("id") not in known
        ]
        if len(found) != 1:
            self._unknown(
                release, operation,
                f"Исход запроса {action} не установлен: в списке Render подходящих деплоев {target[:7]} — {len(found)}. "
                "Повторного запроса нет.",
            )
            return False
        return self._accept(release, operation, found[0])

    def _unknown(self, release: ProdRelease, operation: Operation, reason: str) -> None:
        with self.store.db.locked_transaction() as conn:
            self.queue.ops.finish(conn, operation, OpStatus.unknown, detail=reason[:300])
            self._close_in(conn, release, P.stopped, reason)

    def _observe(self, release: ProdRelease, deploy_id: str) -> tuple[str, bool]:
        own = self.render.get_deploy(deploy_id)
        foreign = any(created_of(deploy) > created_of(own) for deploy in self.render.list_deploys())
        self._answered(release)
        status = str(own.get("status"))
        return status, foreign or status == "deactivated"

    def _tracked(self, result: DeployResult | RollbackResult, status: str) -> Any:
        finished = result.finished_at or (self.queue.clock() if is_terminal(status) else None)
        return result.model_copy(update={"render_status": status, "finished_at": finished})

    def _check(self, expected: str) -> Any:
        return check_version(self.service, self.settings, self.queue.clock, self.queue.pause, expected)

    def _poll(self, release: ProdRelease) -> bool:
        status, foreign = self._observe(release, release.deploy.render_deploy_id)
        deploy = self._tracked(release.deploy, status)
        if foreign:
            return self._close(
                release, P.stopped, "Во время деплоя prod в Render появился деплой вне фабрики: отката нет.", deploy=deploy
            )
        if status in FAILED:
            return self._close(
                release, P.failed, f"Деплой Render завершился статусом {status}. Прежняя версия продолжает работать.",
                deploy=deploy.model_copy(update={"error": f"Render: {status}"}),
            )
        if status == LIVE:
            self._save(release, status=P.verifying.value, deploy=deploy)
            return True
        if status == release.deploy.render_status:
            return False
        self._save(release, deploy=deploy)
        return True

    def _verify(self, release: ProdRelease) -> bool:
        status, foreign = self._observe(release, release.deploy.render_deploy_id)
        result = release.verify
        if result is None and status == LIVE and not foreign:
            result = self._check(release.commit_sha)
            if result is None:
                return False
            status, foreign = self._observe(release, release.deploy.render_deploy_id)
        if foreign or status != LIVE:
            return self._close(
                release, P.stopped, "Во время проверки prod в Render появился деплой вне фабрики: отката нет.", verify=result
            )
        if release.verify is not None:
            if self._register(release, release.commit_sha, "release"):
                self._close(release, P.released, None)
            return False
        if result.ok:
            deploy = release.deploy.model_copy(update={"published_sha": result.version})
            self._save(release, verify=result, deploy=deploy)
            return True
        with self.store.db.locked_transaction() as conn:
            target = conn.fetchone(
                "SELECT previous_deploy_id FROM prod_releases WHERE id = :id", {"id": release.id}
            )["previous_deploy_id"]
            rollback = RollbackResult(
                target_sha=release.previous_sha, target_deploy_id=target, render_deploy_id=None, render_status=None,
                started_at=self.queue.clock(), finished_at=None, verify=None, error=None,
            )
            self._save_in(conn, release, status=P.rolling_back.value, verify=result, rollback=rollback)
            operation, _ = self.queue.ops.begin_in(
                conn, PROD_ROLLBACK, f"{PROD_ROLLBACK}:{release.id}", release.task_id, release.id
            )
        return self._send(release, operation, lambda: self.render.rollback(target))

    def _poll_rollback(self, release: ProdRelease) -> bool:
        rollback = release.rollback
        status, foreign = self._observe(release, rollback.render_deploy_id)
        if rollback.verify is not None and status == LIVE and not foreign:
            if self._register(release, rollback.target_sha, "rollback"):
                self._close(
                    release, P.failed,
                    f"Проверка {release.commit_sha[:7]} на prod не пройдена: {release.verify.error}. "
                    f"Выполнен откат к {rollback.target_sha[:7]}.",
                )
            return False
        tracked = self._tracked(rollback, status)
        if status == LIVE and not foreign:
            result = self._check(rollback.target_sha)
            if result is None:
                return False
            _, foreign = self._observe(release, rollback.render_deploy_id)
            tracked = tracked.model_copy(update={"verify": result, "error": result.error})
            if not foreign:
                if not result.ok:
                    return self._close(
                        release, P.stopped, f"Проверка после отката не пройдена: {result.error}", rollback=tracked
                    )
                self._save(release, rollback=tracked)
                return True
        if foreign:
            return self._close(
                release, P.stopped, "Во время отката prod в Render появился деплой вне фабрики.", rollback=tracked
            )
        if status in FAILED:
            return self._close(release, P.stopped, f"Откат Render завершился статусом {status}.", rollback=tracked)
        if status == rollback.render_status:
            return False
        self._save(release, rollback=tracked)
        return True

    def _register(self, release: ProdRelease, sha: str, change: str) -> bool:
        try:
            self._registry().register_prod(self.url, sha, change, release.id)
        except StageRefused as error:
            return self._close(release, P.stopped, f"Реестр сред отклонил запись версии {sha[:7]}: {error.message}.")
        except FactoryError:
            reason = f"Реестр сред недоступен: версия {sha[:7]} проверена, но не записана. Фабрика повторит запись."
            if release.reason != reason:
                self._save(release, reason=reason)
            return False
        return True
