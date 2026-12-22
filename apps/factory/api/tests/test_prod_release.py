from dataclasses import replace

import httpx
import pytest
from conftest import BASE_URL, FakeRender, FakeService, split_full
from fastapi.testclient import TestClient
from test_release_queue import Crash, published, q  # noqa: F401

from app.errors import FactoryError
from app.prod_release import ProdReleases
from app.release import ReleaseWorker
from app.render import RenderClient, is_terminal
from app.schemas import ProdReleaseRequest, TaskEventType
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


def test_foreign_deploy_is_not_rolled_back(p):
    stage = on_stage(p)
    p.prod_service.broken.add(stage.commit_sha[:7])
    current = worker(p)
    confirm(p, current, stage.commit_sha)
    current.run_once()
    p.prod_render.set("dep-2", "live")
    p.prod_render.add("a" * 40, "live")
    release = finish(p, current)
    assert release.status == "stopped"
    assert [path for path, _ in p.prod_render.posts()] == ["/deploys"]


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
