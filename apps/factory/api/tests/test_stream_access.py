import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from app.registry import Registry
from app.schemas import TaskEventType
from app.sessions import token_hash
from conftest import OTHER_HASH

pytestmark = pytest.mark.pg

COOKIE = "__Host-factory_session"
INTERVAL = 0.3
LIMIT = 2.0
MARGIN = 1.0
PAST = "2020-01-01T00:00:00.000000Z"


def url_of(kind, task_id):
    return "/api/events" if kind == "all" else f"/api/tasks/{task_id}/events"


def open_stream(client, url, headers=None):
    stream = SimpleNamespace(status=None, body=None, lines=[], opened=threading.Event(), ended=threading.Event())

    def run():
        try:
            with client.stream("GET", url, headers=headers or {}) as response:
                stream.status = response.status_code
                if response.status_code != 200:
                    response.read()
                    stream.body = response.json()
                stream.opened.set()
                for line in response.iter_lines():
                    stream.lines.append((time.monotonic(), line))
        finally:
            stream.ended_at = time.monotonic()
            stream.opened.set()
            stream.ended.set()

    threading.Thread(target=run, daemon=True).start()
    assert stream.opened.wait(10)
    return stream


def wait_for_line(stream, line, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(item == line for _, item in stream.lines):
            return
        time.sleep(0.01)
    raise AssertionError(f"нет строки {line!r}")


def events_of(stream):
    return [json.loads(line[len("data: "):]) for _, line in stream.lines if line.startswith("data: ")]


def expire_cache(app):
    store = app.state.sessions
    now = store.clock()
    store.clock = lambda: now + 5.0


def event(factory, task_id):
    return factory.store.add_event(task_id, TaskEventType.role_started, {"step": "check"})


@pytest.fixture
def participant(factory):
    app = factory.new_app(sse_check_seconds=INTERVAL)
    login, account_id = factory.admin.create(display_name="Мария")
    client, me = factory.sign_in(login, app=app)
    task_id = factory.queued_task(me["id"])
    return SimpleNamespace(app=app, login=login, account_id=account_id, client=client, me=me, task_id=task_id)


def change_access(factory, user, change):
    if change == "logout":
        token = user.client.cookies[COOKIE]
        response = factory.client(user.app).delete("/api/factory-session", headers={"Cookie": f"{COOKIE}={token}"})
        assert response.status_code == 204
    elif change == "expire":
        with factory.store.db.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET expires_at = :past WHERE token_hash = :hash",
                {"past": PAST, "hash": token_hash(user.client.cookies[COOKIE])},
            )
    elif change == "reset":
        factory.admin.reset(user.login, OTHER_HASH)
    elif change == "registry":
        factory.registry.down = True
    else:
        factory.admin.set_state(user.login, change)
    expire_cache(user.app)


@pytest.mark.parametrize("kind", ["all", "task"])
@pytest.mark.parametrize("change", ["logout", "expire", "reset", "suspend", "revoke", "registry"])
def test_idle_stream_closes_without_new_events(factory, participant, kind, change):
    other_login, _ = factory.admin.create(display_name="Ира")
    other, _ = factory.sign_in(other_login, app=participant.app)
    url = url_of(kind, participant.task_id)
    stream = open_stream(participant.client, url)
    watcher = open_stream(other, url)
    wait_for_line(stream, ": ping")
    wait_for_line(watcher, ": ping")
    last_before = factory.store.last_event_id()
    changed = time.monotonic()
    change_access(factory, participant, change)
    assert stream.ended.wait(INTERVAL + LIMIT + MARGIN)
    assert stream.ended_at - changed <= INTERVAL + LIMIT + MARGIN
    assert all(item["event_id"] <= last_before for item in events_of(stream))
    created = event(factory, participant.task_id)
    factory.registry.down = False
    if change != "registry":
        deadline = time.monotonic() + 3
        while created.event_id not in [item["event_id"] for item in events_of(watcher)]:
            assert time.monotonic() < deadline and not watcher.ended.is_set()
            time.sleep(0.02)
    factory.client(participant.app).delete(
        "/api/factory-session", headers={"Cookie": f"{COOKIE}={other.cookies[COOKIE]}"}
    )
    assert watcher.ended.wait(INTERVAL + LIMIT + MARGIN)


@pytest.mark.parametrize("closer", ["timer", "before_send"])
@pytest.mark.parametrize("kind", ["all", "task"])
def test_continuous_stream_closes_and_holds_back_new_events(factory, kind, closer):
    interval = INTERVAL if closer == "timer" else 5.0
    app = factory.new_app(sse_check_seconds=interval)
    login, _ = factory.admin.create()
    client, me = factory.sign_in(login, app=app)
    task_id = factory.queued_task(me["id"])
    stop = threading.Event()

    def produce():
        while not stop.is_set():
            event(factory, task_id)
            time.sleep(0.03)

    producer = threading.Thread(target=produce, daemon=True)
    stream = open_stream(client, url_of(kind, task_id))
    producer.start()
    try:
        deadline = time.monotonic() + 5
        while len(events_of(stream)) < 10:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        changed = time.monotonic()
        factory.admin.set_state(login, "suspend")
        if closer == "before_send":
            expire_cache(app)
        last_before = factory.store.last_event_id()
        bound = INTERVAL + LIMIT + MARGIN if closer == "timer" else 0.2 + MARGIN
        assert stream.ended.wait(bound)
        assert stream.ended_at - changed <= bound
    finally:
        stop.set()
        producer.join()
    delivered = [item["event_id"] for item in events_of(stream)]
    assert delivered == sorted(delivered) and len(delivered) == len(set(delivered))
    if closer == "before_send":
        assert max(delivered) <= last_before


@pytest.mark.parametrize("kind", ["all", "task"])
def test_logout_while_reading_events_withholds_them(factory, kind):
    app = factory.new_app(sse_check_seconds=5.0)
    client, me = factory.login(app=app)
    task_id = factory.queued_task(me["id"])
    token = client.cookies[COOKIE]
    last_existing = factory.store.last_event_id()
    stream = open_stream(client, url_of(kind, task_id))
    wait_for_line(stream, f"id: {last_existing}" if kind == "task" else ": ping")
    store = app.state.store
    read = store.events_after

    def logout_during_read(*args, **kwargs):
        events = read(*args, **kwargs)
        if any(item.event_id > last_existing for item in events):
            with factory.store.db.transaction() as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = :hash", {"hash": token_hash(token)})
        return events

    store.events_after = logout_during_read
    created = event(factory, task_id)
    assert stream.ended.wait(0.2 + MARGIN)
    assert created.event_id not in [item["event_id"] for item in events_of(stream)]


def test_periodic_check_runs_without_traffic_and_with_traffic(factory, participant):
    stream = open_stream(participant.client, url_of("all", participant.task_id))
    wait_for_line(stream, ": ping")
    start = factory.registry.calls.count("status")
    time.sleep(INTERVAL * 5 + 0.1)
    idle = factory.registry.calls.count("status") - start
    stop = threading.Event()

    def produce():
        while not stop.is_set():
            event(factory, participant.task_id)
            time.sleep(0.02)

    producer = threading.Thread(target=produce, daemon=True)
    producer.start()
    start = factory.registry.calls.count("status")
    time.sleep(INTERVAL * 5 + 0.1)
    busy = factory.registry.calls.count("status") - start
    stop.set()
    producer.join()
    factory.admin.set_state(participant.login, "revoke")
    assert stream.ended.wait(INTERVAL + LIMIT + MARGIN)
    assert idle >= 4 and busy >= 4


def black_hole():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    held = []

    def accept():
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            held.append(connection)

    threading.Thread(target=accept, daemon=True).start()
    return server, held


def test_stream_check_has_two_second_budget(factory, participant):
    server, held = black_hole()
    hung = Registry(f"postgresql://factory:secret@127.0.0.1:{server.getsockname()[1]}/vibe")
    try:
        stream = open_stream(participant.client, url_of("task", participant.task_id))
        wait_for_line(stream, ": ping")
        started = time.monotonic()
        participant.app.state.sessions.registry = hung
        assert stream.ended.wait(INTERVAL + LIMIT + MARGIN)
        assert stream.ended_at - started <= INTERVAL + LIMIT + MARGIN
    finally:
        participant.app.state.sessions.registry = factory.registry
        hung.close()
        server.close()
        for connection in held:
            connection.close()


def test_default_stream_check_closes_within_seven_seconds(factory):
    app = factory.new_app()
    login, _ = factory.admin.create()
    client, _ = factory.sign_in(login, app=app)
    stream = open_stream(client, "/api/events")
    wait_for_line(stream, ": ping")
    changed = time.monotonic()
    factory.admin.set_state(login, "revoke")
    assert stream.ended.wait(8)
    assert stream.ended_at - changed <= 7.0


def test_reconnect_after_outage_resumes_from_last_event_id(factory, participant):
    first = event(factory, participant.task_id)
    stream = open_stream(participant.client, "/api/events", {"Last-Event-ID": str(first.event_id - 1)})
    wait_for_line(stream, f"id: {first.event_id}")
    factory.registry.down = True
    expire_cache(participant.app)
    assert stream.ended.wait(INTERVAL + LIMIT + MARGIN)
    missed = [event(factory, participant.task_id).event_id for _ in range(3)]
    headers = {"Last-Event-ID": str(first.event_id)}
    refused = open_stream(participant.client, "/api/events", headers)
    assert refused.status == 503 and refused.body["code"] == "access_unavailable"
    factory.registry.down = False
    resumed = open_stream(participant.client, "/api/events", headers)
    assert resumed.status == 200
    wait_for_line(resumed, f"id: {missed[-1]}")
    assert [item["event_id"] for item in events_of(resumed)] == missed
    factory.admin.set_state(participant.login, "revoke")
    assert resumed.ended.wait(INTERVAL + LIMIT + MARGIN)


def test_stream_with_cached_status_opens_and_closes_at_first_check(factory, participant):
    factory.registry.down = True
    stream = open_stream(participant.client, url_of("task", participant.task_id))
    assert stream.status == 200
    assert stream.ended.wait(INTERVAL + LIMIT + MARGIN)
    expire_cache(participant.app)
    refused = open_stream(participant.client, url_of("task", participant.task_id))
    assert refused.status == 503 and refused.body["code"] == "access_unavailable"
    factory.registry.down = False


def test_client_disconnect_and_reconnect_keep_order(factory, participant):
    with participant.client.stream("GET", url_of("task", participant.task_id)) as response:
        lines = response.iter_lines()
        assert next(lines) == ": ping"
        first = json.loads(next(line for line in lines if line.startswith("data: "))[len("data: "):])
    missed = [event(factory, participant.task_id).event_id for _ in range(2)]
    stream = open_stream(
        participant.client, url_of("task", participant.task_id), {"Last-Event-ID": str(first["event_id"])}
    )
    wait_for_line(stream, f"id: {missed[-1]}")
    received = [item["event_id"] for item in events_of(stream)]
    assert received == sorted(received) and len(received) == len(set(received))
    assert first["event_id"] not in received and set(missed) <= set(received)
    factory.admin.set_state(participant.login, "revoke")
    assert stream.ended.wait(INTERVAL + LIMIT + MARGIN)


@pytest.mark.parametrize("kind", ["all", "task"])
def test_reconnect_after_logout_is_unauthorized(factory, participant, kind):
    token = participant.client.cookies[COOKIE]
    assert participant.client.delete("/api/factory-session").status_code == 204
    stream = open_stream(factory.client(participant.app), url_of(kind, participant.task_id), {"Cookie": f"{COOKIE}={token}"})
    assert stream.status == 401 and stream.body["code"] == "unauthorized"
