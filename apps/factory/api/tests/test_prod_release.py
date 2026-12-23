from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import httpx
import pytest
from conftest import BASE_URL, FakeRender, FakeService, split_full
from fastapi.testclient import TestClient
from test_release_queue import Crash, published, q  # noqa: F401

from app.config import Settings
from app.errors import FactoryError
from app.prod_release import ProdReleases
from app.registry import access_unavailable
from app.release import ReleaseWorker
from app.render import RenderClient, is_terminal
from app.schemas import ProdReleaseRequest, ReleaseStatus, TaskEventType
from app.service_check import ServiceCheck

URL = "https://prod.example.org"


@pytest.fixture
def p(q):  # noqa: F811
    q.prod_service = FakeService(q.base[:7])
    q.prod_render = FakeRender(q.prod_service, q.base)
    q.registry = q.factory.registry
    q.registry.prod.append({"url": URL, "commit_sha": q.base, "change": "register", "release_ref": None})
    return q


def worker(p):
    current = p.worker()
    settings = replace(p.settings, prod_service_url=URL)
    client = httpx.Client(base_url="https://api.render.com", transport=httpx.MockTransport(p.prod_render.handler))
    current.prod = ProdReleases(settings, p.store, current.queue, RenderClient(client, "render-test-key", "srv-test"))
    current.prod.service = ServiceCheck(httpx.Client(transport=httpx.MockTransport(p.prod_service.handler)), URL)
    return current


def on_stage(p, name="A"):
    sha = p.push(f"apps/chat/web/src/{name}.tsx", f"export const {name} = 1\n")
    release = p.candidate(sha, base=p.release_sha if hasattr(p, "release_sha") else None)
    published(p, release)
    p.release_sha = sha
    return p.release(release.id)


def confirm(p, current, sha, key="release-prod-1"):
    return current.prod.create(p.admin_participant, ProdReleaseRequest(commit_sha=sha, idempotency_key=key))


def refused(p, current, sha, key):
    with pytest.raises(FactoryError) as caught:
        confirm(p, current, sha, key)
    return caught.value


def finish(p, current):
    for _ in range(4):
        current.run_once()
        for deploy in p.prod_render.deploys:
            if not is_terminal(deploy["status"]):
                p.prod_render.set(deploy["id"], "live")
    return current.prod.state().releases[0]


def crash_on(monkeypatch, current, method, call):
    real, calls = getattr(current.prod, method), []

    def crashing(*args, **kwargs):
        calls.append(method)
        if len(calls) == call:
            raise Crash()
        return real(*args, **kwargs)

    monkeypatch.setattr(current.prod, method, crashing)


def stage_view(p, release):
    return p.release(release.id), p.task(release.task_id), p.state(), p.store.list_releases(), p.origin.main()


def test_stage_version_is_released_to_prod_and_registered(p):
    stage = on_stage(p)
    before = stage_view(p, stage)
    current = worker(p)
    assert current.prod.state().can_release
    release = confirm(p, current, stage.commit_sha)
    assert (release.status, release.commit_sha, release.stage_release_id) == ("deploying", stage.commit_sha, stage.id)
    release = finish(p, current)
    assert (release.status, release.previous_sha, release.verify.ok) == ("released", p.base, True)
    assert p.prod_service.version == stage.commit_sha[:7]
    assert p.prod_render.posts() == [("/deploys", {"commitId": stage.commit_sha})]
    assert p.registry.prod[1:] == [
        {"url": URL, "commit_sha": stage.commit_sha, "change": "release", "release_ref": release.id}
    ]
    state = current.prod.state()
    assert (state.prod_sha, state.can_release) == (stage.commit_sha, False)
    assert state.unavailable_reason == "Версия stage уже работает на prod."
    statuses = [event.payload["status"] for event in p.events(stage.task_id, TaskEventType.prod_status)]
    assert list(dict.fromkeys(statuses)) == ["deploying", "verifying", "released"]
    assert stage_view(p, stage) == before


def test_broken_version_returns_prod_to_previous_sha(p):
    stage = on_stage(p)
    before = stage_view(p, stage)
    p.prod_service.broken.add(stage.commit_sha[:7])
    current = worker(p)
    confirm(p, current, stage.commit_sha)
    release = finish(p, current)
    assert (release.status, release.verify.ok, release.rollback.verify.ok) == ("failed", False, True)
    assert release.reason.endswith(f"Выполнен откат к {p.base[:7]}.")
    assert p.prod_service.version == p.base[:7]
    assert p.prod_render.posts() == [("/deploys", {"commitId": stage.commit_sha}), ("/rollback", {"deployId": "dep-1"})]
    assert [(row["commit_sha"], row["change"]) for row in p.registry.prod[1:]] == [(p.base, "rollback")]
    assert stage_view(p, stage) == before
    assert on_stage(p, "B").is_published


def test_slow_start_within_default_window_is_released(p):
    stage = on_stage(p)
    current = worker(p)
    current.prod.settings = replace(current.prod.settings, verify_seconds=Settings.verify_seconds)
    confirm(p, current, stage.commit_sha)
    ready = p.clock() + timedelta(seconds=200)

    def starting(request):
        p.clock.offset += timedelta(seconds=20)
        p.prod_service.down = p.clock() < ready

    p.prod_service.on_request = starting
    release = finish(p, current)
    assert (release.status, release.verify.ok, release.rollback) == ("released", True, None)
    assert release.verify.attempts > 1


def test_repeated_request_returns_same_release(p):
    stage = on_stage(p)
    current = worker(p)
    first = confirm(p, current, stage.commit_sha)
    assert confirm(p, current, stage.commit_sha).id == first.id
    assert refused(p, current, stage.commit_sha, "release-prod-2").code == "decision_not_allowed"
    finish(p, current)
    assert confirm(p, current, stage.commit_sha).status == "released"
    assert len(current.prod.state().releases) == len(p.prod_render.posts()) == 1


def test_changed_stage_version_requires_new_confirmation(p):
    old = on_stage(p)
    new = on_stage(p, "B")
    current = worker(p)
    error = refused(p, current, old.commit_sha, "release-prod-1")
    assert (error.status, error.code) == (409, "version_mismatch")
    assert current.prod.state().releases == []
    assert confirm(p, current, new.commit_sha, "release-prod-2").commit_sha == new.commit_sha


RELEASE_POINTS = [("_accept", 1), ("_check", 1), ("_register", 1), ("_close", 1)]


@pytest.mark.parametrize("point", split_full(RELEASE_POINTS, ("_accept", 1)))
def test_restart_during_release_does_not_deploy_twice(p, monkeypatch, point):
    stage = on_stage(p)
    current = worker(p)
    confirm(p, current, stage.commit_sha)
    crash_on(monkeypatch, current, *point)
    with pytest.raises(Crash):
        finish(p, current)
    release = finish(p, worker(p))
    assert release.status == "released"
    assert [path for path, _ in p.prod_render.posts()] == ["/deploys"]
    assert len(p.registry.prod) == 2


ROLLBACK_POINTS = [("_accept", 2), ("_check", 2), ("_register", 1), ("_close", 1)]


@pytest.mark.parametrize("point", split_full(ROLLBACK_POINTS, ("_accept", 2)))
def test_restart_during_rollback_does_not_roll_back_twice(p, monkeypatch, point):
    stage = on_stage(p)
    p.prod_service.broken.add(stage.commit_sha[:7])
    current = worker(p)
    confirm(p, current, stage.commit_sha)
    crash_on(monkeypatch, current, *point)
    with pytest.raises(Crash):
        finish(p, current)
    release = finish(p, worker(p))
    assert (release.status, p.prod_service.version) == ("failed", p.base[:7])
    assert [path for path, _ in p.prod_render.posts()] == ["/deploys", "/rollback"]
    assert len(p.registry.prod) == 2


@pytest.mark.full
def test_restart_before_deploy_request_stops_without_request(p, monkeypatch):
    stage = on_stage(p)
    current = worker(p)
    confirm(p, current, stage.commit_sha)
    crash_on(monkeypatch, current, "_send", 1)
    with pytest.raises(Crash):
        current.run_once()
    release = finish(p, worker(p))
    assert (release.status, p.prod_render.posts()) == ("stopped", [])


def paths(p):
    return [path for path, _ in p.prod_render.posts()]


def deployed(p, broken=False):
    stage = on_stage(p)
    if broken:
        p.prod_service.broken.add(stage.commit_sha[:7])
    current = worker(p)
    confirm(p, current, stage.commit_sha)
    current.run_once()
    return stage, current


def answer(current, handler):
    client = httpx.Client(base_url="https://api.render.com", transport=httpx.MockTransport(handler))
    current.prod.render.http = client


@pytest.mark.parametrize("case", ["http502", "same_sha_again", "two_deploys"])
def test_lost_deploy_answer_is_reconciled_without_second_request(p, case):
    stage = on_stage(p)
    current = worker(p)
    if case == "same_sha_again":
        p.prod_service.broken.add(stage.commit_sha[:7])
        confirm(p, current, stage.commit_sha)
        assert finish(p, current).status == "failed"
        p.prod_service.broken.clear()
    before = paths(p)
    confirm(p, current, stage.commit_sha, "release-prod-2")

    def lost(request):
        response = p.prod_render.handler(request)
        return httpx.Response(502) if request.method == "POST" else response

    answer(current, lost)
    current.run_once()
    answer(current, p.prod_render.handler)
    if case == "two_deploys":
        p.prod_render.add(stage.commit_sha, "build_in_progress")
    release = finish(p, current)
    assert release.status == ("stopped" if case == "two_deploys" else "released")
    if case == "two_deploys":
        assert release.reason.startswith("Исход запроса деплоя не установлен")
    assert paths(p) == [*before, "/deploys"]


@pytest.mark.parametrize("moment", ["deploy", "check", "registry", "rollback_registry"])
def test_foreign_deploy_stops_release_and_keeps_registry(p, moment):
    broken = moment in ("check", "rollback_registry")
    _, current = deployed(p, broken)

    def foreign():
        p.prod_render.add("a" * 40, "live")

    if moment == "deploy":
        p.prod_render.add("a" * 40, "build_in_progress")
    else:
        p.prod_render.set("dep-2", "live")
    if moment == "check":
        p.prod_service.on_version = foreign
    if moment == "rollback_registry":
        current.run_once()
        p.prod_render.set("dep-3", "live")
    if moment.endswith("registry"):
        p.registry.down = True
        current.run_once()
        assert "Реестр сред недоступен" in current.prod.state().releases[0].reason
        p.registry.down = False
        foreign()
    current.run_once()
    release = current.prod.state().releases[0]
    assert release.status == "stopped" and "вне фабрики" in release.reason
    assert paths(p) == ["/deploys", "/rollback"][: 2 if moment == "rollback_registry" else 1]
    assert len(p.registry.prod) == 1


@pytest.mark.parametrize("broken", [False, True])
def test_registry_record_is_repeated_after_outage(p, broken):
    stage, current = deployed(p, broken)
    p.registry.down = True
    release = finish(p, current)
    assert release.status == ("rolling_back" if broken else "verifying")
    assert "Реестр сред недоступен" in release.reason
    p.registry.down = False
    assert finish(p, current).status == ("failed" if broken else "released")
    assert [row["commit_sha"] for row in p.registry.prod[1:]] == [p.base if broken else stage.commit_sha]


@pytest.mark.parametrize("case", ["refused", "broken_previous"])
def test_failed_rollback_stops_release_and_allows_new_one(p, case):
    stage, current = deployed(p, broken=True)
    p.prod_render.set("dep-2", "live")
    if case == "refused":
        p.prod_render.post_status = 400
    else:
        p.prod_service.broken.add(p.base[:7])
    assert finish(p, current).status == "stopped"
    assert len(p.registry.prod) == 1
    p.prod_render.post_status = None
    p.prod_service.broken.clear()
    confirm(p, current, stage.commit_sha, "release-prod-2")
    p.registry.down = True
    assert finish(p, current).status == "failed"
    p.registry.down = False
    confirm(p, current, stage.commit_sha, "release-prod-3")
    assert finish(p, current).status == "released"


def set_queue(p, **fields):
    with p.store.db.locked_transaction() as conn:
        p.store.set_queue(conn, **fields)


def stop_by_factory(p, current, stage):
    p.prod_service.broken.add(stage.commit_sha[:7])
    confirm(p, current, stage.commit_sha)
    current.run_once()
    p.prod_render.set("dep-2", "live")
    p.prod_render.post_status = 400
    assert finish(p, current).status == "stopped"
    p.registry.prod.append(p.registry.prod[0] | {"commit_sha": "b" * 40})


@pytest.mark.parametrize(("code", "prepare", "live"), [
    ("not_configured", lambda p, current, stage: setattr(current.prod, "render", None), None),
    ("registry_unavailable", lambda p, current, stage: setattr(p.registry, "down", True), None),
    ("prod_not_registered", lambda p, current, stage: p.registry.prod.clear(), None),
    ("prod_url_mismatch", lambda p, current, stage: p.registry.prod[0].update(url="https://other.example.org"), None),
    ("prod_release_active", lambda p, current, stage: confirm(p, current, stage.commit_sha), None),
    ("stage_release_active", lambda p, current, stage: set_queue(p, active_release_id=stage.id), None),
    ("stage_release_blocked", lambda p, current, stage: set_queue(p, release_blocked_by=stage.id), None),
    ("stage_not_verified", lambda p, current, stage: p.factory.add_candidate(
        stage.task_id, commit_sha="c" * 40, expected_previous_sha=stage.commit_sha, status=ReleaseStatus.failed), None),
    ("render_unavailable", lambda p, current, stage: setattr(p.prod_render, "down", True), None),
    ("render_deploy_active", lambda p, current, stage: p.prod_render.add("a" * 40, "build_in_progress"), "base"),
    ("live_deploy_not_found", lambda p, current, stage: p.prod_render.deploys.clear(), None),
    ("prod_version_mismatch", lambda p, current, stage: p.prod_render.add("a" * 40, "live"), "foreign"),
    ("already_released", lambda p, current, stage: (confirm(p, current, stage.commit_sha), finish(p, current)), "stage"),
    ("rollback_deploy_not_found", stop_by_factory, "stage"),
    (None, lambda p, current, stage: (stop_by_factory(p, current, stage), p.registry.prod.pop()), "stage"),
])
def test_state_has_reason_code_and_live_version(p, code, prepare, live):
    stage = on_stage(p)
    current = worker(p)
    prepare(p, current, stage)
    state = current.prod.state()
    assert (state.can_release, state.unavailable_code) == (code is None, code)
    assert state.live_sha == {"base": p.base, "stage": stage.commit_sha, "foreign": "a" * 40, None: None}[live]


@pytest.mark.parametrize(("code", "prepare"), [
    ("stage_release_active", lambda p, stage: set_queue(p, active_release_id=stage.id, release_blocked_by=stage.id)),
    ("render_deploy_active", lambda p, stage: (
        p.prod_render.deploys.clear(), p.prod_render.add("a" * 40, "build_in_progress"))),
])
def test_first_reason_in_contract_order_is_returned(p, code, prepare):
    stage = on_stage(p)
    current = worker(p)
    prepare(p, stage)
    assert current.prod.state().unavailable_code == code


def test_running_render_deploy_closes_release(p):
    stage = on_stage(p)
    current = worker(p)
    deploy = p.prod_render.add("a" * 40, "build_in_progress")
    assert "выполняется деплой prod" in current.prod.state().unavailable_reason
    assert refused(p, current, stage.commit_sha, "release-prod-1").code == "decision_not_allowed"
    deploy["status"] = "canceled"
    assert current.prod.state().can_release


@pytest.mark.parametrize("released", [False, True])
def test_unregistered_live_version_closes_release_until_registered(p, released):
    stage = on_stage(p)
    current = worker(p)
    if released:
        confirm(p, current, stage.commit_sha)
        finish(p, current)
    before = paths(p)
    foreign = "a" * 40
    p.prod_render.add(foreign, "live")
    state = current.prod.state()
    assert not state.can_release and state.unavailable_reason.startswith("На prod работает версия aaaaaaa")
    assert refused(p, current, stage.commit_sha, "release-prod-2").message == state.unavailable_reason
    assert paths(p) == before
    p.registry.prod.append(p.registry.prod[0] | {"commit_sha": foreign})
    p.prod_service.broken.add(stage.commit_sha[:7])
    confirm(p, current, stage.commit_sha, "release-prod-3")
    assert (finish(p, current).status, p.prod_service.version) == ("failed", foreign[:7])


def test_released_deploy_missing_in_registry_closes_release(p):
    stage, current = deployed(p)
    assert finish(p, current).status == "released"
    p.registry.prod.append(p.registry.prod[0])
    state = current.prod.state()
    assert (state.can_release, state.prod_sha) == (False, p.base)
    assert state.unavailable_reason.startswith(f"На prod работает версия {stage.commit_sha[:7]}")


def test_foreign_version_before_deploy_request_is_not_replaced(p):
    stage = on_stage(p)
    current = worker(p)
    confirm(p, current, stage.commit_sha)
    p.prod_render.add("a" * 40, "live")
    release = finish(p, current)
    assert (release.status, paths(p)) == ("failed", [])
    assert "На prod работает версия aaaaaaa" in release.reason


@pytest.mark.parametrize(("status", "code"), [("deploying", 401), ("verifying", 404), ("rolling_back", 404)])
def test_render_error_has_reason_and_time_limit(p, status, code):
    _, current = deployed(p, broken=True)
    if status != "deploying":
        p.prod_render.set("dep-2", "live")
        current.prod.step()
    if status == "rolling_back":
        current.prod.step()
    checks = len(p.prod_service.requests)
    answer(current, lambda request: httpx.Response(code))
    current.run_once()
    release = current.prod.state().releases[0]
    assert (release.status, release.reason) == (status, f"Render не сообщает состояние prod: HTTP {code}.")
    answer(current, p.prod_render.handler)
    if status != "verifying":
        current.run_once()
        assert current.prod.state().releases[0].reason is None
    answer(current, lambda request: httpx.Response(code))
    current.run_once()
    p.clock.offset = timedelta(minutes=29)
    current.run_once()
    assert current.prod.state().releases[0].status == status
    p.clock.offset = timedelta(minutes=31)
    current.run_once()
    release = current.prod.state().releases[0]
    assert release.status == "stopped" and f"HTTP {code}" in release.reason
    assert len(p.prod_service.requests) == checks


def test_stage_works_without_prod_settings(p):
    stage = on_stage(p)
    state = p.current.prod.state()
    assert (state.configured, state.can_release, state.stage_sha) == (False, False, stage.commit_sha)
    body = {"commit_sha": stage.commit_sha, "idempotency_key": "release-prod-1"}
    anonymous = TestClient(p.app, base_url=BASE_URL, headers={"Origin": BASE_URL})
    assert anonymous.get("/api/prod-releases").status_code == 401
    assert anonymous.post("/api/prod-releases", json=body).status_code == 401
    response = p.admin.post("/api/prod-releases", json=body)
    assert (response.status_code, response.json()["code"]) == (409, "decision_not_allowed")
    assert p.admin.get("/api/prod-releases").json()["releases"] == []


@pytest.mark.parametrize("case", ["registered", "empty", "registry_down"])
def test_registry_versions_are_shown_without_release_settings(factory, monkeypatch, case):
    client, _ = factory.login()
    stage_sha, prod_sha = "a" * 40, "b" * 40
    if case != "empty":
        factory.registry.versions.append({"url": "https://stage.example.org", "commit_sha": stage_sha})
        factory.registry.prod.append({"url": URL, "commit_sha": prod_sha})
    if case == "registry_down":
        monkeypatch.setattr(factory.registry, "current", Mock(side_effect=access_unavailable()))
    network = Mock(side_effect=AssertionError("внешний запрос"))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", network)
    state = client.get("/api/prod-releases").json()
    expected = (stage_sha, prod_sha) if case == "registered" else (None, None)
    assert (state["stage_sha"], state["prod_sha"]) == expected
    assert (state["configured"], state["can_release"]) == (False, False)
    assert state["unavailable_reason"] == f"Выпуск на prod не настроен. {state['configuration_error']}"
    response = client.post("/api/prod-releases", json={"commit_sha": stage_sha, "idempotency_key": "release-prod-1"})
    assert (response.status_code, response.json()["message"]) == (409, state["unavailable_reason"])
    network.assert_not_called()


@pytest.mark.parametrize(("changes", "error"), [
    ({}, None),
    ({"render_prod_service_id": ""}, "RENDER_PROD_SERVICE_ID"),
    ({"render_prod_service_id": "srv-test"}, "разными"),
    ({"prod_service_url": "https://other.example.org"}, "FACTORY_PROD_SERVICE_URL"),
])
def test_prod_settings_do_not_disable_stage(factory, release_setup, monkeypatch, changes, error):
    monkeypatch.setattr(ReleaseWorker, "start", lambda self: None)
    settings = {"render_prod_service_id": "srv-prod", "prod_service_url": URL} | changes
    app = factory.new_app(**release_setup.settings, **settings)
    client, _ = factory.login(app=app)
    assert client.get("/api/release-queue").json()["configured"]
    state = client.get("/api/prod-releases").json()
    assert state["configured"] == (error is None)
    assert error is None or error in state["configuration_error"]
