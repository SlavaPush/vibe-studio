import json
import threading
from datetime import timedelta

import pytest
from conftest import wait_for
from test_graph import events, spec_required, wait_status

from app.db import to_text, utcnow
from app.schemas import SLOTS_TOTAL, TaskEventType, TaskStatus
from app.tasks import SPEC_TIMEOUT
from app.work_access import AccessWatch

pytestmark = pytest.mark.pg

WAIT = timedelta(minutes=30)
SPEC = {"version": 1, "spec_hash": "sha256:x", "summary": "s", "acceptance_criteria": ["c"], "sources": []}
REASON = SPEC_TIMEOUT.format(30)


def waiting(factory, owner_id, count, ages):
    store = factory.store
    ids = [factory.queued_task(owner_id) for _ in range(count)]
    store.promote_queue()
    now = utcnow()
    for task_id, age in zip(ids, ages):
        factory.set_task(task_id, spec=json.dumps(SPEC))
        store.publish_spec(task_id, None, None)
        if age is not None:
            with store.db.transaction() as conn:
                conn.execute(
                    "UPDATE task_events SET occurred_at = :at WHERE task_id = :id AND type = 'decision_required'",
                    {"at": to_text(now - age), "id": task_id},
                )
    return ids


def required_at(factory, task_id):
    with factory.store.db.connection() as conn:
        return factory.store.spec_required_at(conn, task_id)


def status(factory, task_id):
    return factory.store.get_task(task_id).status


def test_oldest_task_waiting_over_limit_frees_slot_for_queue(factory):
    _, me = factory.login()
    ids = waiting(factory, me["id"], 3, [timedelta(minutes=31), timedelta(minutes=45), timedelta(minutes=40)])
    fourth = factory.queued_task(me["id"])
    assert factory.store.slots_used() == SLOTS_TOTAL
    cancelled = factory.store.release_stale_slot(utcnow(), WAIT)
    assert cancelled == ids[1]
    task = factory.store.get_task(ids[1])
    assert (task.status, task.halt_reason) == (TaskStatus.cancelled, REASON)
    moved = [item for item in factory.store.events_after(ids[1], 0, 100) if item.type == TaskEventType.status_changed]
    assert moved[-1].payload == {"from": "awaiting_spec_approval", "to": "cancelled", "reason": REASON}
    [finished] = [item for item in factory.store.events_after(ids[1], 0, 100) if item.payload.get("step") == "spec_wait"]
    assert (finished.type, finished.payload["outcome"]) == (TaskEventType.role_finished, "error")
    assert status(factory, fourth) == TaskStatus.awaiting_spec_approval
    assert [status(factory, task_id) for task_id in (ids[0], ids[2])] == [TaskStatus.awaiting_spec_approval] * 2
    assert factory.store.release_stale_slot(utcnow(), WAIT) is None


def test_boundary_is_strictly_more_than_thirty_minutes(factory):
    _, me = factory.login()
    ids = waiting(factory, me["id"], 3, [timedelta(minutes=12), timedelta(minutes=11), timedelta(minutes=10)])
    factory.queued_task(me["id"])
    required = required_at(factory, ids[0])
    assert factory.store.release_stale_slot(required + WAIT, WAIT) is None
    assert status(factory, ids[0]) == TaskStatus.awaiting_spec_approval
    assert factory.store.release_stale_slot(required + WAIT + timedelta(microseconds=1), WAIT) == ids[0]


def test_no_release_without_queue_or_with_free_slot(factory):
    _, me = factory.login()
    ids = waiting(factory, me["id"], 3, [timedelta(hours=2)] * 3)
    later = utcnow() + timedelta(hours=1)
    assert factory.store.release_stale_slot(later, WAIT) is None
    assert [status(factory, task_id) for task_id in ids] == [TaskStatus.awaiting_spec_approval] * 3
    factory.set_task(ids[1], status="awaiting_integration")
    queued = factory.queued_task(me["id"])
    assert factory.store.slots_used() == 2
    assert factory.store.release_stale_slot(later, WAIT) is None
    assert [status(factory, task_id) for task_id in (ids[0], ids[2])] == [TaskStatus.awaiting_spec_approval] * 2
    assert status(factory, queued) == TaskStatus.queued


def test_task_without_ready_spec_keeps_slot(factory):
    _, me = factory.login()
    ids = [factory.queued_task(me["id"]) for _ in range(3)]
    factory.store.promote_queue()
    factory.queued_task(me["id"])
    assert factory.store.release_stale_slot(utcnow() + timedelta(hours=5), WAIT) is None
    assert [status(factory, task_id) for task_id in ids] == [TaskStatus.awaiting_spec_approval] * 3


def test_concurrent_approval_and_release_give_one_transition(factory):
    client, me = factory.login()
    ids = waiting(factory, me["id"], 3, [timedelta(minutes=50), timedelta(minutes=5), timedelta(minutes=5)])
    factory.queued_task(me["id"])
    version = factory.store.get_task(ids[0]).version
    barrier = threading.Barrier(2)
    results = {}

    def release():
        barrier.wait()
        results["watch"] = factory.store.release_stale_slot(utcnow(), WAIT)

    def approve():
        barrier.wait()
        results["owner"] = client.post(
            f"/api/tasks/{ids[0]}/decisions",
            json={"decision": "approve_spec", "expected_version": version, "idempotency_key": "approve-race"},
        ).status_code

    threads = [threading.Thread(target=release), threading.Thread(target=approve)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    moves = [
        item.payload["to"] for item in factory.store.events_after(ids[0], 0, 100)
        if item.type == TaskEventType.status_changed and item.payload["from"] == "awaiting_spec_approval"
    ]
    assert len(moves) == 1
    if results["owner"] == 200:
        assert (moves, results["watch"]) == (["developing"], None)
    else:
        assert (moves, results["watch"], results["owner"]) == (["cancelled"], ids[0], 409)


def test_retry_restarts_wait_from_new_decision(factory):
    _, me = factory.login()
    ids = waiting(factory, me["id"], 3, [timedelta(hours=3), timedelta(hours=2), timedelta(hours=1)])
    factory.queued_task(me["id"])
    with factory.store.db.locked_transaction() as conn:
        conn.execute(
            "INSERT INTO decisions (id, participant_id, idempotency_key, operation, object_id, request_hash, decision, "
            "expected_version, recorded_at) VALUES ('dec_retry', :owner, 'retry-1', 'task_decision', :task, 'x', 'retry', "
            "1, :now)",
            {"owner": me["id"], "task": ids[0], "now": to_text(utcnow())},
        )
        factory.store.record_event(
            conn, ids[0], TaskEventType.decision_recorded,
            {"decision": "retry", "decision_id": "dec_retry", "participant_id": me["id"]},
        )
    assert required_at(factory, ids[0]) is None
    assert factory.store.release_stale_slot(utcnow(), WAIT) == ids[1]


def test_watch_releases_slot_and_starts_fourth_task_without_requests(factory, origin, tmp_path):
    app = factory.graph_app(origin, tmp_path, access_check_seconds=0.1, slot_check_seconds=0.1)
    store = app.state.store
    _, me = factory.login(app=app)
    ids = [factory.queued_task(me["id"]) for _ in range(3)]
    store.promote_queue()
    for task_id in ids:
        spec_required(app, task_id)
    fourth = factory.queued_task(me["id"])
    assert store.get_task(fourth).status == TaskStatus.queued
    watch = app.state.runner.watch
    watch.clock = lambda: utcnow() + WAIT + timedelta(minutes=1)
    wait_status(app, fourth, TaskStatus.awaiting_spec_approval, timeout=10)
    cancelled = [task_id for task_id in ids if store.get_task(task_id).status == TaskStatus.cancelled]
    assert len(cancelled) == 1
    assert store.get_task(cancelled[0]).halt_reason == REASON
    spec_required(app, fourth)
    assert len(app.state.gateway.role_calls("supervisor", fourth)) == 1
    wait_for(lambda: store.slots_used() == SLOTS_TOTAL, 5, "slots")
    assert len([event for event in events(app, cancelled[0], TaskEventType.status_changed) if event.payload["to"] == "cancelled"]) == 1


def test_slot_check_runs_once_a_minute(factory):
    ticks = iter([0.0, 30.0, 59.9, 60.0, 61.0, 120.0])
    watch = AccessWatch(factory.settings, factory.store, monotonic=lambda: next(ticks))
    seen = []
    factory.store.release_stale_slot = lambda now, wait: seen.append(now) or None
    for _ in range(6):
        watch.slots()
    assert len(seen) == 3
    assert all(abs((item - utcnow()).total_seconds()) < 60 for item in seen)
