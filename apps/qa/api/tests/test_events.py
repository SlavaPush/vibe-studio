import json
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from access.tests import test_registry as registry
from app import events, schemas


def read_event(stream):
    assert stream.status == 200 and stream.getheader("Content-Type").startswith("text/event-stream")
    line = stream.readline()
    assert line.startswith(b"id: ")
    assert stream.readline() == b"event: qa_event\n"
    data = stream.readline()
    assert data.startswith(b"data: ")
    value = schemas.Event.model_validate_json(data[6:])
    assert value.event_id == int(line[4:])
    assert stream.readline() == b"\n"
    return json.loads(data[6:])


def test_overview_cursor(user):
    assert user.request("GET", "/api/overview")["last_event_id"] == 0
    task = user.create()
    overview = user.request("GET", "/api/overview")
    assert overview["last_event_id"] == 4
    assert [(item["kind"], item["object_id"]) for item in overview["queue"]] == [("run", task["first_run_id"])]
    user.request("POST", f"/api/runs/{task['first_run_id']}/cancel",
                 {"idempotency_key": "cancel-after-overview", "expected_version": 1})
    with user.connect("GET", "/api/events", **{"Last-Event-ID": str(overview["last_event_id"])}) as stream:
        assert [read_event(stream)["event_id"] for _ in range(2)] == [5, 6]
    updated = user.request("GET", "/api/overview")
    assert updated["last_event_id"] == 6 and updated["queue"] == []


def test_resume_and_duplicate(user, clients):
    other = clients().login()
    for value in ("", "-1", "1.5", "abc", "+1"):
        user.request("GET", "/api/events?after=" + value, status=422, error="validation_error")
    for value in ("1", "9" * 200):
        user.request("GET", "/api/events?after=" + value, status=409, error="cursor_invalid")
    user.request("GET", "/api/tasks/tsk_missing/events", status=404, error="not_found")
    with other.connect("GET", "/api/events?after=0") as stream:
        task = user.create()
        first, second = read_event(stream), read_event(stream)
        assert [first["event_id"], second["event_id"]] == [1, 2]
        assert stream.readline() == b"id: 3\n"
    path = "/api/tasks/" + task["id"] + "/events"
    with other.connect("GET", path + "?after=999", **{"Last-Event-ID": "2"}) as stream:
        third, fourth = read_event(stream), read_event(stream)
        assert [third["type"], fourth["type"]] == ["test_changed", "run_created"]
        assert third["event_id"] == 3
        user.create()
        cancel = "/api/runs/" + task["first_run_id"] + "/cancel"
        body = {"idempotency_key": "cancel-and-resume", "expected_version": 1}
        user.request("POST", cancel, body)
        user.request("POST", cancel, body)
        fifth, sixth = read_event(stream), read_event(stream)
        assert [fifth["event_id"], sixth["event_id"]] == [9, 10]
        assert [fifth["seq"], sixth["seq"]] == [5, 6]
        assert [fifth["status"], sixth["status"]] == ["queued", "cancelled"]
    with other.connect("GET", path + "?after=2") as stream:
        assert [read_event(stream) for _ in range(4)] == [third, fourth, fifth, sixth]
    with user.connect("GET", "/api/events?after=4") as stream:
        assert [read_event(stream)["event_id"] for _ in range(6)] == list(range(5, 11))
    user.request("GET", path, status=422, error="validation_error", **{"Last-Event-ID": "null"})
    user.request("GET", path + "?after=11", status=409, error="cursor_invalid")


def append(conn, task):
    conn.execute("SELECT qa.append_event(%s, 'task_changed', %s, 'ready', NULL, 'Проверка порядка.')", (task, task))


@pytest.mark.parametrize("rollback", [False, True])
def test_event_commit_order(user, db, rollback):
    first = user.create()["id"]
    second = user.create()["id"]
    with registry.connect("qa_api") as writer, registry.connect("qa_runner") as runner, ThreadPoolExecutor(1) as pool:
        with writer.transaction() as transaction:
            append(writer, first)
            pending = pool.submit(append, runner, second)
            deadline = time.monotonic() + 3
            while not db.execute("""
                SELECT 1 FROM pg_locks WHERE pid = %s AND locktype = 'advisory' AND NOT granted
            """, (runner.info.backend_pid,)).fetchone():
                assert time.monotonic() < deadline and not pending.done()
                time.sleep(0.01)
            assert db.execute("SELECT max(event_id) FROM qa.events").fetchone() == (8,)
            assert user.request("GET", "/api/overview")["last_event_id"] == 8
            if rollback:
                raise psycopg.Rollback(transaction)
        pending.result(timeout=3)
    expected = [(9, second, 5)] if rollback else [(9, first, 5), (10, second, 5)]
    assert db.execute("SELECT event_id, task_id, seq FROM qa.events WHERE event_id > 8 ORDER BY 1").fetchall() == expected
    assert user.request("GET", "/api/overview")["last_event_id"] == expected[-1][0]
    with user.connect("GET", "/api/events?after=8") as stream:
        for event_id, task, seq in expected:
            row = read_event(stream)
            assert (row["event_id"], row["task_id"], row["seq"]) == (event_id, task, seq)


def test_ping_and_logout_before_batch(user, clients, monkeypatch):
    other = clients().login()
    assert events.PING_SECONDS == 15
    monkeypatch.setattr(events, "PING_SECONDS", 1)
    with user.connect("GET", "/api/events") as stream:
        assert stream.readline() == b": ping\n"
        assert stream.readline() == b"\n"
        user.request("DELETE", "/api/session", status=204)
        other.create()
        assert stream.read() == b""


def test_continuous_stream_checks_fresh_status(user, db):
    task = user.create()
    with user.connect("GET", "/api/events?after=4") as stream:
        assert stream.status == 200
        registry.set_state(user.credentials["login"], "suspend")
        start = time.monotonic()
        while time.monotonic() - start < 7:
            append(db, task["id"])
            line = stream.readline()
            if not line:
                break
            assert line.startswith(b"id: ")
            assert stream.readline() == b"event: qa_event\n"
            assert stream.readline().startswith(b"data: ")
            assert stream.readline() == b"\n"
        assert time.monotonic() - start < 7
    user.request("GET", "/api/me", status=401, error="unauthorized")
