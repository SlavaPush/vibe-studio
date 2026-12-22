import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import psycopg
import pytest
from conftest import Factory, PgAdmin, split_full
from test_release_queue import Crash, admit, failed_verification, published, q  # noqa: F401

from app.db import Database
from app.registry import Registry, access_unavailable
from app.schemas import ReleaseKind

STAGE_URL = "https://stage.example.org"
STAGE_METHODS = ("request_stage", "take_stage", "release_stage", "stage_queue", "register_stage")


OPEN = threading.local()
TRANSACTION = Database._transaction


@contextmanager
def tracked_transaction(self: Database, locked: bool) -> Iterator[Any]:
    kinds = OPEN.__dict__.setdefault("kinds", [])
    kinds.append("locked_transaction" if locked else "transaction")
    try:
        with TRANSACTION(self, locked) as conn:
            yield conn
    finally:
        kinds.pop()


def open_transactions() -> list[str]:
    return list(OPEN.__dict__.get("kinds", []))


class StageRegistry:
    def __init__(self, inner: Registry) -> None:
        self.inner = inner
        self.down: set[str] = set()
        self.lose: set[str] = set()
        self.crash: dict[str, str] = {}
        self.results: list[tuple[str, Any]] = []
        self.locked: list[str] = []
        self.lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        target = getattr(self.inner, name)
        if name not in STAGE_METHODS:
            return target

        def call(*args: Any) -> Any:
            for kind in open_transactions():
                self.locked.append(f"{name} в {kind}")
            if name in self.down:
                raise access_unavailable()
            with self.lock:
                moment = self.crash.pop(name, None) if self.crash.get(name) == "before" else None
            if moment:
                raise Crash()
            result = target(*args)
            with self.lock:
                self.results.append((name, result))
                moment = self.crash.pop(name, None)
            if moment:
                raise Crash()
            if name in self.lose:
                raise access_unavailable()
            return result

        return call


def reset_stage(stand: Any) -> None:
    stand.run(
        "registry_owner",
        "UPDATE environments.stage_requests SET state = 'released', lease_until = NULL WHERE state <> 'released'",
    )
    current = stand.run("registry_admin", "SELECT url FROM environments.current() WHERE environment = 'stage'")
    if not current or current[0][0] != STAGE_URL:
        stand.run(
            "registry_admin", "SELECT environments.register('stage', %s, %s, NULL, 'register', NULL)",
            (STAGE_URL, "a" * 40),
        )


@pytest.fixture
def factory(database_url, tmp_path, registry_stand, monkeypatch):
    monkeypatch.setattr(Database, "_transaction", tracked_transaction)
    stand = registry_stand.stand
    reset_stage(stand)
    registry = StageRegistry(Registry(registry_stand.url))
    instance = Factory(database_url, tmp_path, registry=registry, admin=PgAdmin(stand))
    instance.stand = stand
    yield instance
    instance.close()
    reset_stage(stand)


def stand_of(q) -> Any:
    return q.factory.stand


def requests(q, object_id: str) -> list[dict[str, Any]]:
    rows = stand_of(q).run(
        "registry_owner",
        "SELECT request_no, kind, initiator, state FROM environments.stage_requests WHERE object_id = %s "
        "ORDER BY request_no",
        (object_id,),
    )
    return [dict(zip(("request_no", "kind", "initiator", "state"), row)) for row in rows]


def versions(q, release_id: str) -> list[tuple[str, str]]:
    return [
        tuple(row) for row in stand_of(q).run(
            "registry_owner",
            "SELECT change, commit_sha FROM environments.versions WHERE release_ref = %s ORDER BY version_no",
            (release_id,),
        )
    ]


def current_stage(q) -> tuple[str, str | None]:
    row = stand_of(q).run(
        "registry_admin", "SELECT commit_sha, release_ref FROM environments.current() WHERE environment = 'stage'"
    )[0]
    return row[0], row[1]


def local(q, release_id: str) -> dict[str, Any]:
    with q.store.db.connection() as conn:
        return conn.fetchone(
            "SELECT stage_request, stage_initiator, stage_state, stage_wait FROM release_candidates WHERE id = :id",
            {"id": release_id},
        )


def admin_register_refused(q, sha: str) -> str:
    with pytest.raises(psycopg.Error) as refused:
        stand_of(q).run(
            "registry_admin", "SELECT environments.register('stage', %s, %s, NULL, 'register', NULL)", (STAGE_URL, sha)
        )
    return refused.value.sqlstate


class QA:
    def __init__(self, q, kind: str) -> None:
        self.stand = stand_of(q)
        self.kind = kind
        self.object_id = f"{'run' if kind == 'run' else 'tsk'}_{secrets.token_hex(6)}"
        self.number = None

    def take(self) -> bool:
        if self.kind == "run":
            return self.stand.run("qa_runner", "SELECT environments.take_stage(%s, 'Мария')", (self.object_id,))[0][0]
        if self.number is None:
            self.number = self.stand.run(
                "qa_runner", "SELECT environments.request_research(%s, 'Мария')", (self.object_id,)
            )[0][0]
        return self.stand.run("qa_runner", "SELECT environments.take_research(%s)", (self.number,))[0][0]

    def release(self) -> None:
        if self.kind == "run":
            self.stand.run("qa_runner", "SELECT environments.release_stage(%s)", (self.object_id,))
        else:
            self.stand.run("qa_runner", "SELECT environments.release_research(%s)", (self.number,))


def new_release(q, content: str = "export const a = 1\n", base: str | None = None):
    sha = q.push("apps/chat/web/src/A.tsx", content)
    return q.candidate(sha, base), sha


def posted(q) -> list[str]:
    return [path for path, _ in q.render.posts()]


def answer(q, kind: str) -> None:
    q.render.hide_new = True
    if kind == "timeout":
        q.render.lose_post = True
        return
    original = q.render.handler

    def handler(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if request.method != "POST":
            return response
        if kind == "broken":
            return httpx.Response(200, text="<html>accepted</html>")
        return httpx.Response(200, json={"deploy": "queued"})

    q.render.handler = handler


def restore(q) -> None:
    q.render.lose_post = False
    q.render.__dict__.pop("handler", None)


def held_only(q, release_id: str, kind: str = "release") -> int:
    [row] = requests(q, release_id)
    assert (row["kind"], row["state"]) == (kind, "held")
    stage = local(q, release_id)
    assert (stage["stage_request"], stage["stage_state"]) == (row["request_no"], "held")
    return row["request_no"]


def freed_once(q, release_id: str, expected: list[tuple[str, str]]) -> None:
    assert [row["state"] for row in requests(q, release_id)] == ["released"]
    assert local(q, release_id)["stage_state"] == "released"
    assert versions(q, release_id) == expected


def test_registry_is_real_and_release_ids_pass_registry_format(q):
    assert isinstance(q.factory.registry.inner, Registry)
    release, _ = new_release(q)
    assert release.id.startswith("rel_") and len(release.id) == 16 and release.id[4:].isalnum()


def test_release_holds_stage_from_request_to_registration(q):
    release, sha = new_release(q)
    worker = q.worker()
    q.settle(worker)
    assert q.release(release.id).status == "deploying"
    number = held_only(q, release.id)
    assert requests(q, release.id)[0]["initiator"] == "Vibe Factory"
    assert local(q, release.id)["stage_initiator"] == "Vibe Factory"
    assert admin_register_refused(q, sha) == "55006"
    qa = QA(q, "run")
    assert qa.take() is False
    q.render.set("dep-2", "live")
    q.settle(worker)
    assert q.release(release.id).status == "released"
    freed_once(q, release.id, [("release", sha)])
    assert current_stage(q) == (sha, release.id)
    assert local(q, release.id)["stage_request"] == number
    assert qa.take() is True
    qa.release()
    q.settle(q.worker())
    assert posted(q) == ["/deploys"]
    assert versions(q, release.id) == [("release", sha)]
    assert q.factory.registry.locked == []


def test_manual_rollback_has_own_rollback_request(q):
    release, sha = new_release(q)
    admit(q, sha, task_id=release.task_id)
    worker = published(q, release)
    freed_once(q, release.id, [("release", sha)])
    assert q.decide(release.id, "rollback", "manual-stage", reason="Кнопка ломает вход").status_code == 200
    [rollback] = [item for item in q.store.list_releases() if item.kind == ReleaseKind.rollback]
    q.settle(worker)
    held_only(q, rollback.id, "rollback")
    assert requests(q, rollback.id)[0]["initiator"] == "Вячеслав"
    q.settle(q.worker())
    assert requests(q, rollback.id)[0]["initiator"] == "Вячеслав"
    q.render.set("dep-3", "live")
    q.settle(worker)
    assert q.release(rollback.id).status == "released"
    freed_once(q, rollback.id, [("rollback", q.base)])
    assert current_stage(q) == (q.base, rollback.id)
    assert posted(q) == ["/deploys", "/rollback"]
    assert q.factory.registry.locked == []


def test_auto_rollback_uses_release_request_until_rollback_is_checked(q):
    worker, release, sha = failed_verification(q)
    assert q.release(release.id).status == "rolling_back"
    held_only(q, release.id)
    assert QA(q, "run").take() is False
    q.settle(q.worker())
    held_only(q, release.id)
    q.render.set("dep-3", "live")
    q.settle(worker)
    assert q.release(release.id).status == "failed"
    freed_once(q, release.id, [("rollback", q.base)])
    assert current_stage(q) == (q.base, release.id)
    assert posted(q) == ["/deploys", "/rollback"]
    assert q.factory.registry.locked == []


@pytest.mark.parametrize("kind", ["run", "research"])
def test_release_waits_for_qa_holder_without_render_request(q, kind):
    qa = QA(q, kind)
    assert qa.take() is True
    release, sha = new_release(q)
    worker = q.worker()
    q.settle(worker)
    current = q.release(release.id)
    assert (current.status, current.deploy, current.blocked_reason) == ("pending", None, None)
    assert posted(q) == []
    stage = local(q, release.id)
    assert stage["stage_state"] == "waiting"
    assert "stage удерживает обращение" in stage["stage_wait"] and qa.object_id in stage["stage_wait"]
    q.settle(q.worker())
    assert local(q, release.id)["stage_request"] == stage["stage_request"]
    assert len(requests(q, release.id)) == 1
    assert q.task(release.task_id).status == "awaiting_release"
    qa.release()
    q.settle(worker)
    assert q.release(release.id).status == "deploying"
    assert held_only(q, release.id) == stage["stage_request"]
    assert local(q, release.id)["stage_wait"] is None
    q.render.set("dep-2", "live")
    q.settle(worker)
    freed_once(q, release.id, [("release", sha)])
    assert posted(q) == ["/deploys"]


@pytest.mark.parametrize("kind", ["run", "research"])
def test_qa_request_waits_for_release_until_registration(q, kind):
    release, sha = new_release(q)
    worker = q.worker()
    q.settle(worker)
    qa = QA(q, kind)
    assert qa.take() is False
    q.render.set("dep-2", "live")
    assert qa.take() is False
    q.settle(worker)
    freed_once(q, release.id, [("release", sha)])
    assert qa.take() is True
    second, _ = new_release(q, "export const a = 2\n", sha)
    q.settle(worker)
    assert q.release(second.id).status == "pending"
    assert "stage удерживает обращение" in local(q, second.id)["stage_wait"]
    qa.release()
    q.settle(worker)
    assert q.release(second.id).status == "deploying"


@pytest.mark.parametrize("kind", ["timeout", "broken", "unexpected"])
def test_unknown_deploy_answer_keeps_stage_and_is_not_repeated(q, kind):
    release, sha = new_release(q)
    answer(q, kind)
    worker = q.worker()
    q.settle(worker)
    restore(q)
    assert [op["status"] for op in q.ops(release.id)] == ["started"]
    held_only(q, release.id)
    for _ in range(3):
        q.settle(q.worker())
    current = q.release(release.id)
    assert [op["status"] for op in q.ops(release.id)] == ["unknown"]
    assert current.status == "deploying" and "не установлен" in current.blocked_reason
    assert len(q.render.posts()) == 1
    held_only(q, release.id)
    qa = QA(q, "run")
    assert qa.take() is False
    assert admin_register_refused(q, sha) == "55006"
    q.settle(q.worker())
    assert qa.take() is False
    assert len(q.render.posts()) == 1
    assert versions(q, release.id) == []


def test_lost_answer_found_and_confirmed_registers_once(q):
    release, sha = new_release(q)
    q.render.lose_post = True
    q.settle(q.worker())
    q.render.lose_post = False
    restarted = q.worker()
    q.settle(restarted)
    assert [(op["kind"], op["status"]) for op in q.ops(release.id)] == [("deploy", "succeeded")]
    held_only(q, release.id)
    q.render.set("dep-2", "live")
    q.settle(restarted)
    q.settle(q.worker())
    freed_once(q, release.id, [("release", sha)])
    assert posted(q) == ["/deploys"]


def test_lost_answer_found_and_failed_check_rolls_back_in_same_request(q):
    release, sha = new_release(q)
    q.service.broken.add(sha[:7])
    q.render.lose_post = True
    q.settle(q.worker())
    q.render.lose_post = False
    restarted = q.worker()
    q.settle(restarted)
    q.render.set("dep-2", "live")
    q.settle(restarted)
    assert q.release(release.id).status == "rolling_back"
    held_only(q, release.id)
    q.settle(q.worker())
    held_only(q, release.id)
    assert posted(q) == ["/deploys", "/rollback"]
    q.render.set("dep-3", "live")
    q.settle(q.worker())
    assert q.release(release.id).status == "failed"
    freed_once(q, release.id, [("rollback", q.base)])
    assert posted(q) == ["/deploys", "/rollback"]


def test_lost_answer_not_found_is_released_after_resume_without_second_deploy(q):
    release, _ = new_release(q)
    answer(q, "timeout")
    q.settle(q.worker())
    restore(q)
    q.settle(q.worker())
    assert [op["status"] for op in q.ops(release.id)] == ["unknown"]
    held_only(q, release.id)
    response = q.decide(release.id, "resume_releases", "resume-stage")
    assert response.status_code == 200, response.json()
    assert q.release(release.id).status == "failed"
    held_only(q, release.id)
    q.settle(q.current)
    freed_once(q, release.id, [])
    q.settle(q.worker())
    assert len(q.render.posts()) == 1
    assert QA(q, "run").take() is True


@pytest.mark.parametrize("found", [True, False])
def test_lost_rollback_answer_keeps_release_request(q, found):
    release, sha = new_release(q)
    q.service.broken.add(sha[:7])
    worker = q.worker()
    q.settle(worker)
    q.render.lose_post, q.render.hide_new = True, not found
    q.render.set("dep-2", "live")
    q.settle(worker)
    q.render.lose_post = False
    q.settle(q.worker())
    held_only(q, release.id)
    if found:
        assert q.release(release.id).rollback.render_deploy_id == "dep-3"
        q.render.set("dep-3", "live")
        q.settle(q.worker())
        assert q.release(release.id).status == "failed"
        freed_once(q, release.id, [("rollback", q.base)])
    else:
        assert [(op["kind"], op["status"]) for op in q.ops(release.id)] == [
            ("deploy", "succeeded"), ("rollback", "unknown")
        ]
        q.settle(q.worker())
        held_only(q, release.id)
        assert QA(q, "research").take() is False
        assert q.decide(release.id, "resume_releases", "resume-rollback").status_code == 200
        held_only(q, release.id)
        q.settle(q.current)
        freed_once(q, release.id, [])
    assert posted(q) == ["/deploys", "/rollback"]
    q.settle(q.worker())
    assert posted(q) == ["/deploys", "/rollback"]


@pytest.mark.pg
def test_transaction_check_reports_registry_call_inside_factory_lock(q):
    registry = q.factory.registry
    registry.stage_queue()
    with q.store.db.locked_transaction():
        registry.stage_queue()
    with q.store.db.transaction():
        registry.stage_queue()
    assert registry.locked == ["stage_queue в locked_transaction", "stage_queue в transaction"]


@pytest.mark.parametrize(("fate", "point"), [
    ("newer", "request_crash"), ("newer", "request_lost"), ("newer", "take_crash"), ("newer", "take_lost"),
    ("halted", "request_crash"), ("rollback", "request_crash"),
])
def test_interrupted_request_is_freed_when_candidate_is_not_continued(q, point, fate):
    registry = q.factory.registry
    base = q.base
    deploys = []
    if fate == "rollback":
        first, base = new_release(q)
        admit(q, base, task_id=first.task_id)
        published(q, first)
        freed_once(q, first.id, [("release", base)])
        deploys = ["/deploys"]
    release, _ = new_release(q, "export const a = 2\n", base)
    name, how = point.split("_")
    if how == "crash":
        registry.crash[f"{name}_stage"] = "after"
        with pytest.raises(Crash):
            q.settle(q.worker())
    else:
        registry.lose.add(f"{name}_stage")
        q.settle(q.worker())
        registry.lose.clear()
    [orphan] = requests(q, release.id)
    assert orphan["state"] == ("waiting" if name == "request" else "held")
    assert local(q, release.id)["stage_request"] == (None if name == "request" else orphan["request_no"])
    qa = QA(q, "run")
    assert qa.take() is False
    if fate == "newer":
        follower, _ = new_release(q, "export const a = 3\n", base)
    elif fate == "halted":
        q.current.queue._halt(q.release(release.id), "Остановлен вручную в тесте.")
        follower = None
    else:
        assert q.decide(first.id, "rollback", f"rollback-{point}", reason="Откат в тесте").status_code == 200
        [follower] = [item for item in q.store.list_releases() if item.kind == ReleaseKind.rollback]
    for _ in range(3):
        q.settle(q.worker())
    assert [row["state"] for row in requests(q, release.id)] == ["released"]
    assert local(q, release.id)["stage_state"] == "released"
    assert posted(q) == deploys
    assert qa.take() is True
    if follower is not None:
        assert q.release(follower.id).status == "pending"
        assert qa.object_id in local(q, follower.id)["stage_wait"]
    qa.release()
    q.settle(q.worker())
    if follower is not None:
        assert q.release(follower.id).status == "deploying"
        assert len(posted(q)) == len(deploys) + 1
    assert q.release(release.id).deploy is None
    assert q.factory.registry.locked == []


def test_lost_release_answer_is_repeated_and_frees_once(q):
    registry = q.factory.registry
    release, sha = new_release(q)
    worker = q.worker()
    q.settle(worker)
    q.render.set("dep-2", "live")
    registry.lose.add("release_stage")
    q.settle(worker)
    assert [row["state"] for row in requests(q, release.id)] == ["released"]
    assert local(q, release.id)["stage_state"] == "held"
    assert versions(q, release.id) == [("release", sha)]
    registry.lose.clear()
    q.settle(q.worker())
    freed_once(q, release.id, [("release", sha)])
    assert posted(q) == ["/deploys"]


@pytest.mark.parametrize(
    "boundary", split_full(["request", "request_lost", "take", "take_lost", "begin", "post"], "request", "post"),
)
def test_restart_before_deploy_answer_continues_with_same_request(q, monkeypatch, boundary):
    release, sha = new_release(q)
    worker = q.worker()
    registry = q.factory.registry
    if boundary.endswith("_lost"):
        registry.lose.add(f"{boundary.removesuffix('_lost')}_stage")
        q.settle(worker)
        registry.lose.clear()
        assert q.release(release.id).deploy is None
        worker = q.worker()
        q.settle(worker)
        held_only(q, release.id)
        q.render.set("dep-2", "live")
        q.settle(worker)
        freed_once(q, release.id, [("release", sha)])
        assert posted(q) == ["/deploys"]
        return
    if boundary == "request":
        registry.crash["request_stage"] = "after"
    elif boundary == "take":
        registry.crash["take_stage"] = "after"
    elif boundary == "begin":
        monkeypatch.setattr(worker.queue.ops, "begin_in", lambda *args, **kwargs: (_ for _ in ()).throw(Crash()))
    else:
        original = q.render.handler

        def handler(request):
            response = original(request)
            if request.method == "POST":
                raise Crash()
            return response

        q.render.handler = handler
        worker = q.worker()
    with pytest.raises(Crash):
        q.settle(worker)
    restore(q)
    assert len(requests(q, release.id)) == 1
    restarted = q.worker()
    q.settle(restarted)
    assert q.release(release.id).deploy.render_deploy_id == "dep-2"
    number = held_only(q, release.id)
    assert [row["request_no"] for row in requests(q, release.id)] == [number]
    q.render.set("dep-2", "live")
    q.settle(restarted)
    freed_once(q, release.id, [("release", sha)])
    assert posted(q) == ["/deploys"]


@pytest.mark.parametrize("boundary", ["register_before", "register_after", "release_before"])
def test_restart_after_result_registers_then_releases_once(q, boundary):
    release, sha = new_release(q)
    worker = q.worker()
    q.settle(worker)
    q.render.set("dep-2", "live")
    name, moment = boundary.rsplit("_", 1)
    q.factory.registry.crash[f"{name}_stage"] = moment
    with pytest.raises(Crash):
        q.settle(worker)
    assert q.release(release.id).status == "released"
    held_only(q, release.id)
    assert versions(q, release.id) == ([] if boundary == "register_before" else [("release", sha)])
    assert QA(q, "run").take() is False
    q.settle(q.worker())
    freed_once(q, release.id, [("release", sha)])
    assert posted(q) == ["/deploys"]


def test_release_repeat_is_safe_and_stale_number_does_not_free_new_request(q):
    registry = q.factory.registry
    first, first_sha = new_release(q)
    published(q, first)
    old = local(q, first.id)["stage_request"]
    second, sha = new_release(q, "export const a = 2\n", first_sha)
    worker = q.worker()
    q.settle(worker)
    number = held_only(q, second.id)
    assert number != old
    assert registry.release_stage(old) is False
    assert held_only(q, second.id) == number
    q.render.set(q.release(second.id).deploy.render_deploy_id, "live")
    registry.crash["release_stage"] = "before"
    with pytest.raises(Crash):
        q.settle(worker)
    workers = [q.worker(), q.worker()]
    registry.results.clear()
    threads = [threading.Thread(target=item.queue.step) for item in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    freed = [result for name, result in registry.results if name == "release_stage"]
    assert freed.count(True) == 1 and set(freed) <= {True, False}
    freed_once(q, second.id, [("release", sha)])
    for item in workers:
        item.shutdown()


@pytest.mark.parametrize("step", ["request_stage", "take_stage", "stage_queue"])
def test_unavailable_registry_before_access_does_not_start_deploy(q, step):
    registry = q.factory.registry
    qa = QA(q, "run")
    if step == "stage_queue":
        assert qa.take() is True
    release, sha = new_release(q)
    registry.down.add(step)
    q.settle(q.worker())
    q.settle(q.worker())
    current = q.release(release.id)
    assert (current.status, current.deploy, current.blocked_reason) == ("pending", None, None)
    assert posted(q) == []
    assert "Реестр сред недоступен" in local(q, release.id)["stage_wait"]
    registry.down.clear()
    if step == "stage_queue":
        qa.release()
    worker = q.worker()
    q.settle(worker)
    held_only(q, release.id)
    q.render.set("dep-2", "live")
    q.settle(worker)
    freed_once(q, release.id, [("release", sha)])
    assert posted(q) == ["/deploys"]


@pytest.mark.parametrize("step", ["register_stage", "release_stage"])
def test_unavailable_registry_after_result_keeps_stage_held(q, step):
    registry = q.factory.registry
    release, sha = new_release(q)
    worker = q.worker()
    q.settle(worker)
    q.render.set("dep-2", "live")
    registry.down.add(step)
    q.settle(worker)
    q.settle(q.worker())
    assert q.release(release.id).status == "released"
    held_only(q, release.id)
    assert "Реестр сред недоступен" in local(q, release.id)["stage_wait"]
    assert versions(q, release.id) == ([] if step == "register_stage" else [("release", sha)])
    assert QA(q, "research").take() is False
    registry.down.clear()
    q.settle(q.worker())
    freed_once(q, release.id, [("release", sha)])
    assert local(q, release.id)["stage_wait"] is None
    assert posted(q) == ["/deploys"]


def test_unreachable_registry_does_not_start_deploy(q, monkeypatch):
    release, _ = new_release(q)
    unreachable = Registry("postgresql://factory:wrong@127.0.0.1:1/vibe", timeout=0.5)
    monkeypatch.setattr(q.store.access, "registry", unreachable)
    try:
        q.settle(q.worker())
    finally:
        unreachable.close()
    assert q.release(release.id).status == "pending"
    assert posted(q) == []
    assert "Реестр сред недоступен" in local(q, release.id)["stage_wait"]


def test_registry_calls_use_read_committed_whatever_role_default(registry_stand):
    stand = registry_stand.stand
    reset_stage(stand)
    stand.run("postgres", "ALTER ROLE factory SET default_transaction_isolation = 'serializable'")
    registry = Registry(registry_stand.url)
    try:
        assert registry._one("SELECT current_setting('transaction_isolation') AS level", ())["level"] == "read committed"
        release_id = f"rel_{secrets.token_hex(6)}"
        number = registry.request_stage("release", release_id, "Vibe Factory")
        assert registry.request_stage("release", release_id, "Vibe Factory") == number
        assert registry.take_stage(number) is True
        assert registry.release_stage(number) is True
        assert registry.release_stage(number) is False
    finally:
        registry.close()
        stand.run("postgres", "ALTER ROLE factory RESET default_transaction_isolation")
        reset_stage(stand)
