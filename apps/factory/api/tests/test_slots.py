import threading

import pytest

from app import fixtures
from app.schemas import TaskStatus, count_slots
from app.tasks import SIGNAL_SLOT_ACQUIRED

pytestmark = pytest.mark.pg

SLOT_STATUSES = {
    "awaiting_spec_approval",
    "developing",
    "reviewing",
}


@pytest.mark.parametrize("status", list(TaskStatus))
def test_count_slots_for_each_status(status):
    task = fixtures.TASKS[0].model_copy(update={"status": status})
    assert count_slots([task]) == (1 if status.value in SLOT_STATUSES else 0)


def test_count_slots_sums_tasks():
    tasks = [
        fixtures.TASKS[0].model_copy(update={"status": status})
        for status in (
            TaskStatus.queued,
            TaskStatus.developing,
            TaskStatus.reviewing,
            TaskStatus.awaiting_integration,
            TaskStatus.deploying,
            TaskStatus.released,
        )
    ]
    assert count_slots(tasks) == 2


def statuses(client):
    return {task["id"]: task["status"] for task in client.get("/api/tasks").json()}


def test_created_task_is_queued_then_takes_slot(factory):
    client, _ = factory.login()
    signals = []
    factory.store.signal_handlers.append(lambda name, task_id: signals.append((name, task_id)))
    response = factory.post_task(client)
    assert response.status_code == 201
    task = response.json()
    assert task["status"] == "queued"
    assert task["version"] == 1
    assert (task["spec"], task["branch"], task["base_sha"], task["pr_url"]) == (None, None, None, None)
    assert task["changed_files"] == []
    after = client.get(f"/api/tasks/{task['id']}").json()
    assert after["status"] == "awaiting_spec_approval"
    assert after["version"] == 2
    assert signals == [(SIGNAL_SLOT_ACQUIRED, task["id"])]
    assert client.get("/api/slots").json() == {"used": 1, "total": 3}


def test_fourth_task_waits_and_takes_released_slot(factory):
    first, _ = factory.login("Мария")
    second, _ = factory.login("Иван")
    ids = [factory.post_task(first).json()["id"] for _ in range(3)]
    fourth = factory.post_task(second).json()["id"]
    current = statuses(first)
    assert [current[task_id] for task_id in ids] == ["awaiting_spec_approval"] * 3
    assert current[fourth] == "queued"
    assert first.get("/api/slots").json() == {"used": 3, "total": 3}

    task = first.get(f"/api/tasks/{ids[0]}").json()
    response = first.post(
        f"/api/tasks/{ids[0]}/decisions",
        json={"decision": "cancel", "expected_version": task["version"], "idempotency_key": "cancel-first"},
    )
    assert response.status_code == 200
    current = statuses(first)
    assert current[ids[0]] == "cancelled"
    assert current[fourth] == "awaiting_spec_approval"
    assert first.get("/api/slots").json() == {"used": 3, "total": 3}


def test_parallel_promotion_never_exceeds_three_slots(factory):
    _, me = factory.login()
    for _ in range(10):
        factory.queued_task(me["id"])
    barrier = threading.Barrier(10)
    errors = []

    def promote():
        try:
            barrier.wait()
            factory.store.promote_queue()
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=promote) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert factory.store.slots_used() == 3
    assert sum(1 for task in factory.store.list_tasks() if task.status == TaskStatus.queued) == 7


def test_parallel_cancel_and_promote_keep_limit(factory):
    client, me = factory.login()
    ids = [factory.queued_task(me["id"]) for _ in range(8)]
    factory.store.promote_queue()
    barrier = threading.Barrier(6)

    def cancel(task_id):
        barrier.wait()
        task = factory.store.get_task(task_id)
        client.post(
            f"/api/tasks/{task_id}/decisions",
            json={"decision": "cancel", "expected_version": task.version, "idempotency_key": f"cancel-{task_id}"},
        )

    def promote():
        barrier.wait()
        factory.store.promote_queue()

    threads = [threading.Thread(target=cancel, args=(task_id,)) for task_id in ids[:3]]
    threads += [threading.Thread(target=promote) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert factory.store.slots_used() == 3


def test_queued_task_takes_slot_in_new_app_instance(factory):
    _, me = factory.login()
    task_id = factory.queued_task(me["id"])
    assert factory.store.get_task(task_id).status == TaskStatus.queued
    app = factory.new_app()
    assert app.state.store.get_task(task_id).status == TaskStatus.awaiting_spec_approval


def test_restart_keeps_occupied_slots_and_cancel_releases_one(factory):
    client, me = factory.login()
    ids = [factory.queued_task(me["id"]) for _ in range(4)]
    factory.store.promote_queue()
    app = factory.new_app()
    store = app.state.store
    assert store.slots_used() == 3
    assert store.get_task(ids[3]).status == TaskStatus.queued
    restarted = factory.client(app, cookies=client.cookies)
    task = restarted.get(f"/api/tasks/{ids[0]}").json()
    response = restarted.post(
        f"/api/tasks/{ids[0]}/decisions",
        json={"decision": "cancel", "expected_version": task["version"], "idempotency_key": "cancel-after-restart"},
    )
    assert response.status_code == 200
    assert store.get_task(ids[3]).status == TaskStatus.awaiting_spec_approval
    assert store.slots_used() == 3


def test_awaiting_integration_frees_slot_for_queued_task(factory):
    _, me = factory.login()
    ids = [factory.queued_task(me["id"]) for _ in range(4)]
    factory.store.promote_queue()
    assert factory.store.get_task(ids[3]).status == TaskStatus.queued
    factory.set_task(ids[0], status="reviewing")
    signals = []
    factory.store.signal_handlers.append(lambda name, task_id: signals.append((name, task_id)))
    assert factory.store.ensure_status(ids[0], TaskStatus.reviewing, TaskStatus.awaiting_integration)
    assert factory.store.get_task(ids[3]).status == TaskStatus.awaiting_spec_approval
    assert factory.store.slots_used() == 3
    assert ("slot_released", ids[0]) in signals
    assert (SIGNAL_SLOT_ACQUIRED, ids[3]) in signals


def test_retry_takes_free_slot_without_other_requests(factory):
    client, me = factory.login()
    task_id = factory.queued_task(me["id"])
    factory.store.promote_queue()
    factory.set_task(task_id, status="failed")
    task = client.get(f"/api/tasks/{task_id}").json()
    response = client.post(
        f"/api/tasks/{task_id}/decisions",
        json={"decision": "retry", "expected_version": task["version"], "idempotency_key": "retry-once"},
    )
    assert response.status_code == 200
    assert client.get(f"/api/tasks/{task_id}").json()["status"] == "awaiting_spec_approval"
