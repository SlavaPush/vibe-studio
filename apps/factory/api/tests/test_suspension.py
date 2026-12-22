import json
import socket
import threading
import time

import pytest
from conftest import OTHER_HASH, OTHER_PASSWORD, UI_TASK, Factory, PgAdmin, developer_answer, wait_for
from test_graph import approve, decide, events, spec_required, wait_status

from app.registry import Registry
from app.schemas import TaskEventType, TaskStatus
from app.tasks import IntakeOutcome
from app.work_access import LOST, AccessWatch, Verdict

FAST = 0.1
IDLE = 3600.0


@pytest.fixture(params=["fake", "postgres"])
def access(request, database_url, tmp_path):
    if request.param == "fake":
        instance = Factory(database_url, tmp_path)
    else:
        stand = request.getfixturevalue("registry_stand")
        instance = Factory(database_url, tmp_path, registry=Registry(stand.url), admin=PgAdmin(stand.stand))
    yield instance
    instance.close()


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def dead_registry() -> Registry:
    return Registry(f"postgresql://factory:secret@127.0.0.1:{closed_port()}/vibe")


def author(factory, app, name="Мария"):
    login, account_id = factory.admin.create(display_name=name)
    client, me = factory.sign_in(login, app=app)
    return login, account_id, client, me


def waiting_task(factory, app, me):
    task_id = factory.queued_task(me["id"])
    app.state.store.promote_queue()
    spec_required(app, task_id)
    wait_for(lambda: not app.state.runner.active(task_id), 10, "runner idle")
    return task_id


def change(factory, login, kind):
    if kind == "suspend_resume":
        assert factory.admin.set_state(login, "suspend") == "ok"
        assert factory.admin.set_state(login, "resume") == "ok"
    else:
        assert factory.admin.set_state(login, kind) == "ok"


def cancel_reason(kind):
    key = {"suspend": "suspended", "revoke": "revoked", "suspend_resume": "changed"}[kind]
    return f"Задача отменена до начала слияния: {LOST[key]}."


def assert_cancelled(app, task_id, reason, *others):
    task = app.state.store.get_task(task_id)
    assert task.status == TaskStatus.cancelled
    assert task.halt_reason in (reason, *others)
    reason = task.halt_reason
    [moved] = [item for item in events(app, task_id, TaskEventType.status_changed) if item.payload["to"] == "cancelled"]
    assert moved.payload["reason"] == reason
    finished = [item for item in events(app, task_id, TaskEventType.role_finished) if item.payload["step"] == "access"]
    assert [(item.payload["outcome"], item.payload["summary"]) for item in finished] == [("error", reason)]


@pytest.mark.parametrize(("access", "kind"), [
    ("fake", "suspend"),
    pytest.param("fake", "revoke", marks=pytest.mark.full),
    pytest.param("fake", "suspend_resume", marks=pytest.mark.full),
    pytest.param("postgres", "suspend", marks=pytest.mark.full),
    ("postgres", "revoke"),
    pytest.param("postgres", "suspend_resume", marks=pytest.mark.full),
], indirect=["access"])
def test_watch_cancels_waiting_task_without_requests(access, origin, tmp_path, kind):
    app = access.graph_app(origin, tmp_path, access_check_seconds=FAST)
    login, _, _, me = author(access, app)
    task_id = waiting_task(access, app, me)
    with app.state.store.db.connection() as conn:
        assert conn.fetchone("SELECT COUNT(*) AS n FROM tasks WHERE status = 'queued'")["n"] == 0
    calls = len(app.state.gateway.calls)
    change(access, login, kind)
    wait_status(app, task_id, TaskStatus.cancelled, timeout=10)
    seen_between = (cancel_reason("suspend"),) if kind == "suspend_resume" else ()
    assert_cancelled(app, task_id, cancel_reason(kind), *seen_between)
    assert app.state.store.slots_used() == 0
    time.sleep(10 * FAST)
    assert len(app.state.gateway.calls) == calls


def test_default_watch_cancels_within_ten_seconds(factory, origin, tmp_path):
    app = factory.graph_app(origin, tmp_path)
    login, _, _, me = author(factory, app)
    task_id = waiting_task(factory, app, me)
    changed = time.monotonic()
    factory.admin.set_state(login, "revoke")
    wait_status(app, task_id, TaskStatus.cancelled, timeout=12)
    assert time.monotonic() - changed <= 10.0
    assert_cancelled(app, task_id, cancel_reason("revoke"))


def test_reset_keeps_work_of_author(access, origin, tmp_path):
    app = access.graph_app(origin, tmp_path, access_check_seconds=FAST)
    login, _, _, me = author(access, app)
    task_id = waiting_task(access, app, me)
    assert access.admin.reset(login, OTHER_HASH) == "ok"
    time.sleep(20 * FAST)
    assert app.state.store.get_task(task_id).status == TaskStatus.awaiting_spec_approval
    client, _ = access.sign_in(login, OTHER_PASSWORD, app=app)
    approve(client, app, task_id)
    wait_status(app, task_id, TaskStatus.awaiting_integration, TaskStatus.failed, TaskStatus.needs_attention)
    assert app.state.store.get_task(task_id).status == TaskStatus.awaiting_integration


def test_unavailable_registry_does_not_cancel(access, origin, tmp_path):
    app = access.graph_app(origin, tmp_path, access_check_seconds=FAST)
    login, _, _, me = author(access, app)
    task_id = waiting_task(access, app, me)
    work = app.state.store.access
    working = work.registry
    work.registry = dead_registry()
    try:
        access.admin.set_state(login, "suspend")
        time.sleep(20 * FAST)
        assert app.state.store.get_task(task_id).status == TaskStatus.awaiting_spec_approval
    finally:
        work.registry.close()
        work.registry = working
    wait_status(app, task_id, TaskStatus.cancelled, timeout=10)
    assert_cancelled(app, task_id, cancel_reason("suspend"))


def test_pickup_of_queued_task_checks_author_before_model(factory, origin, tmp_path):
    app = factory.graph_app(origin, tmp_path, access_check_seconds=IDLE)
    login, _, _, me = author(factory, app)
    task_id = factory.queued_task(me["id"])
    factory.admin.set_state(login, "suspend")
    factory.admin.set_state(login, "resume")
    app.state.store.promote_queue()
    wait_status(app, task_id, TaskStatus.cancelled)
    assert_cancelled(app, task_id, cancel_reason("suspend_resume"))
    assert app.state.gateway.calls == []


def test_restart_cancels_work_of_suspended_author_without_model_call(factory, origin, tmp_path, monkeypatch):
    app = factory.graph_app(origin, tmp_path, access_check_seconds=IDLE)
    login, _, _, me = author(factory, app)
    task_id = waiting_task(factory, app, me)
    factory.stop_app(app)
    factory.admin.set_state(login, "suspend")
    monkeypatch.setattr(AccessWatch, "start", lambda self: None)
    second = factory.graph_app(origin, tmp_path, access_check_seconds=IDLE)
    wait_status(second, task_id, TaskStatus.cancelled)
    assert_cancelled(second, task_id, cancel_reason("suspend"))
    assert second.state.gateway.calls == []


def test_old_records_without_account_or_number_are_not_continued(factory, origin, tmp_path):
    app = factory.graph_app(origin, tmp_path, access_check_seconds=FAST)
    store = app.state.store
    _, _, _, me = author(factory, app)
    with store.db.transaction() as conn:
        conn.execute(
            "INSERT INTO participants (id, display_name, role, created_at) "
            "VALUES ('prt_old', 'Мария', 'participant', '2026-12-01T00:00:00.000000Z')"
        )
    legacy = store.create_task("prt_old", UI_TASK, IntakeOutcome(True, None), suspension_seq=0).id
    unnumbered = store.create_task(me["id"], UI_TASK, IntakeOutcome(True, None)).id
    store.promote_queue()
    for task_id in (legacy, unnumbered):
        wait_status(app, task_id, TaskStatus.cancelled)
        assert_cancelled(app, task_id, f"Задача отменена до начала слияния: {LOST['legacy']}.")
    assert app.state.gateway.calls == []


def test_retry_after_resume_keeps_old_number_and_is_cancelled(factory, origin, tmp_path, monkeypatch):
    monkeypatch.setattr(AccessWatch, "start", lambda self: None)
    app = factory.graph_app(origin, tmp_path, access_check_seconds=IDLE)
    login, _, _, me = author(factory, app)
    task_id = factory.queued_task(me["id"])
    factory.set_task(task_id, status="needs_attention")
    factory.admin.set_state(login, "suspend")
    factory.admin.set_state(login, "resume")
    client, again = factory.sign_in(login, app=app)
    assert again["id"] == me["id"]
    decide(client, app, task_id, "retry")
    wait_status(app, task_id, TaskStatus.cancelled)
    assert_cancelled(app, task_id, cancel_reason("suspend_resume"))
    with app.state.store.db.connection() as conn:
        assert conn.fetchone("SELECT suspension_seq FROM tasks WHERE id = :id", {"id": task_id})["suspension_seq"] == 0
    assert app.state.gateway.calls == []


def test_lost_access_stops_next_model_call(access, origin, tmp_path, monkeypatch):
    monkeypatch.setattr(AccessWatch, "start", lambda self: None)
    app = access.graph_app(origin, tmp_path, access_check_seconds=FAST)
    login, _, client, me = author(access, app)
    gateway = app.state.gateway

    def first_turn(call):
        access.admin.set_state(login, "suspend")
        return developer_answer("export const draft = 1\n", done=False)

    gateway.handlers["developer"] = first_turn
    task_id = waiting_task(access, app, me)
    approve(client, app, task_id)
    wait_status(app, task_id, TaskStatus.cancelled)
    assert_cancelled(app, task_id, cancel_reason("suspend"))
    assert len(gateway.role_calls("developer", task_id)) == 1
    assert app.state.store.get_task(task_id).usage.model_calls == 2


def test_model_call_waits_while_registry_is_unavailable(factory, origin, tmp_path, monkeypatch):
    monkeypatch.setattr(AccessWatch, "start", lambda self: None)
    app = factory.graph_app(origin, tmp_path, access_check_seconds=FAST)
    _, _, client, me = author(factory, app)
    task_id = waiting_task(factory, app, me)
    factory.registry.down = True
    try:
        approve_body = {
            "decision": "approve_spec", "expected_version": app.state.store.get_task(task_id).version,
            "idempotency_key": "approve-while-down",
        }
        sessions = app.state.sessions
        sessions._statuses.clear()
        factory.registry.down = False
        assert client.get("/api/me").status_code == 200
        factory.registry.down = True
        assert client.post(f"/api/tasks/{task_id}/decisions", json=approve_body).status_code == 200
        time.sleep(20 * FAST)
        assert app.state.gateway.role_calls("developer", task_id) == []
        assert app.state.store.get_task(task_id).status == TaskStatus.developing
    finally:
        factory.registry.down = False
    wait_status(app, task_id, TaskStatus.awaiting_integration, TaskStatus.failed, TaskStatus.needs_attention)
    assert app.state.store.get_task(task_id).status == TaskStatus.awaiting_integration
    assert len(app.state.gateway.role_calls("developer", task_id)) == 1


def test_fast_suspend_and_resume_during_task_creation_cancels_task(factory, origin, tmp_path):
    app = factory.graph_app(origin, tmp_path, access_check_seconds=FAST)
    login, _, client, _ = author(factory, app)
    create = factory.anthropic.messages.create

    def classify(**kwargs):
        factory.admin.set_state(login, "suspend")
        factory.admin.set_state(login, "resume")
        return create(**kwargs)

    factory.anthropic.messages.create = classify
    response = factory.post_task(client)
    assert response.status_code == 201
    task_id = response.json()["id"]
    wait_status(app, task_id, TaskStatus.cancelled)
    assert_cancelled(app, task_id, cancel_reason("suspend_resume"))
    assert app.state.gateway.calls == []


def test_registry_functions_under_factory_role(registry_stand):
    stand = registry_stand.stand
    admin = PgAdmin(stand)
    login, account_id = admin.create(display_name="Мария")
    registry = Registry(registry_stand.url)
    try:
        allowed, status = registry.work_status(account_id)
        assert allowed is True
        assert (status["account_id"], status["state"], status["suspension_seq"], status["is_test"]) == (
            account_id, "active", 0, False
        )
        admin.set_state(login, "suspend")
        admin.set_state(login, "resume")
        missing = "00000000-0000-4000-8000-000000000000"
        found = registry.statuses([account_id, missing])
        assert found[missing] is None
        assert (found[account_id]["state"], found[account_id]["suspension_seq"]) == ("active", 1)
        assert admin.set_paid(False) is True
        try:
            assert registry.paid_allowed() is False
            assert registry.work_status(account_id)[0] is False
        finally:
            admin.set_paid(True)
        assert registry.paid_allowed() is True
        admin.set_state(login, "revoke")
        assert registry.work_status(account_id)[1]["state"] == "revoked"
    finally:
        registry.close()


def test_sweep_reads_statuses_in_one_call(factory):
    _, me = factory.login()
    store = factory.store
    ids = [factory.queued_task(me["id"]) for _ in range(4)]
    store.promote_queue()
    watch = AccessWatch(factory.settings, store)
    before = factory.registry.calls.count("statuses")
    assert watch.sweep() == []
    assert factory.registry.calls.count("statuses") - before == 1
    assert store.access.check(ids[0]).verdict == Verdict.allowed


def test_old_cached_status_is_not_used_for_work(factory):
    login, _ = factory.admin.create()
    client, me = factory.sign_in(login)
    task_id = factory.queued_task(me["id"])
    factory.admin.set_state(login, "suspend")
    assert client.get("/api/me").status_code == 200
    assert factory.store.access.check(task_id).verdict == Verdict.lost


@pytest.mark.pg
def test_concurrent_cancel_by_watch_and_author_gives_one_transition(factory):
    login, _ = factory.admin.create()
    client, me = factory.sign_in(login)
    task_id = factory.queued_task(me["id"])
    factory.store.promote_queue()
    version = factory.store.get_task(task_id).version
    factory.admin.set_state(login, "suspend")
    barrier = threading.Barrier(2)
    results = {}

    def sweep():
        barrier.wait()
        results["watch"] = AccessWatch(factory.settings, factory.store).sweep()

    def cancel():
        barrier.wait()
        results["owner"] = client.post(
            f"/api/tasks/{task_id}/decisions",
            json={"decision": "cancel", "expected_version": version, "idempotency_key": "cancel-race"},
        ).status_code

    threads = [threading.Thread(target=sweep), threading.Thread(target=cancel)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    moves = [item for item in factory.store.events_after(task_id, 0, 100) if item.type == TaskEventType.status_changed]
    assert [item.payload["to"] for item in moves].count("cancelled") == 1
    assert factory.store.get_task(task_id).status == TaskStatus.cancelled
    assert (results["watch"] == [task_id]) != (results["owner"] == 200)


def test_watch_lifecycle_follows_runner(factory, origin, tmp_path):
    app = factory.graph_app(origin, tmp_path, access_check_seconds=FAST)
    watch = app.state.runner.watch
    wait_for(lambda: watch._thread is not None and watch._thread.is_alive(), 5, "watch started")
    factory.stop_app(app)
    assert not watch._thread.is_alive()


def test_cancel_reason_has_no_secret_or_login(access, origin, tmp_path):
    app = access.graph_app(origin, tmp_path, access_check_seconds=FAST)
    login, account_id, _, me = author(access, app)
    task_id = waiting_task(access, app, me)
    access.admin.set_state(login, "revoke")
    wait_status(app, task_id, TaskStatus.cancelled, timeout=10)
    with app.state.store.db.connection() as conn:
        rows = [conn.fetchall(f"SELECT * FROM {table} WHERE task_id = :id", {"id": task_id}) for table in ("task_events", "model_calls")]
        rows.append(conn.fetchall("SELECT * FROM tasks WHERE id = :id", {"id": task_id}))
    text = json.dumps(rows, default=str, ensure_ascii=False)
    assert login not in text and account_id not in text and "secret" not in text
