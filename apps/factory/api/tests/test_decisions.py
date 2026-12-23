import json
import threading

import pytest

from app.schemas import ChangeClass, TaskStatus
from app.tasks import SIGNAL_DECISION_RECORDED, IntakeOutcome

pytestmark = pytest.mark.pg

SPEC = {
    "version": 1,
    "spec_hash": "sha256:spec",
    "summary": "Кнопка копирования ответа.",
    "acceptance_criteria": ["Кнопка есть у завершённых ответов."],
    "sources": [],
}


def decide(client, task_id, decision, version, key):
    return client.post(
        f"/api/tasks/{task_id}/decisions",
        json={"decision": decision, "expected_version": version, "idempotency_key": key},
    )


@pytest.fixture
def owner(factory):
    client, me = factory.login("Мария")
    task_id = factory.queued_task(me["id"])
    factory.store.promote_queue()
    return client, me, task_id


def version_of(factory, task_id):
    return factory.store.get_task(task_id).version


def test_foreign_task_is_forbidden_for_other_participants(factory, owner):
    _, _, task_id = owner
    admin, _ = factory.login("Админ")
    stranger, _ = factory.login("Иван")
    for client in (admin, stranger):
        response = decide(client, task_id, "cancel", version_of(factory, task_id), "foreign-key-1")
        assert response.status_code == 403
        assert response.json()["code"] == "forbidden_not_owner"
    assert factory.store.get_task(task_id).status == TaskStatus.awaiting_spec_approval


def test_version_mismatch(factory, owner):
    client, _, task_id = owner
    response = decide(client, task_id, "cancel", version_of(factory, task_id) - 1, "stale-key-1")
    assert response.status_code == 409
    assert response.json()["code"] == "version_mismatch"


def test_approve_spec_requires_ready_spec(factory, owner):
    client, _, task_id = owner
    response = decide(client, task_id, "approve_spec", version_of(factory, task_id), "approve-early")
    assert response.status_code == 409
    assert response.json()["code"] == "decision_not_allowed"

    factory.set_task(task_id, spec=json.dumps(SPEC))
    signals = []
    factory.store.signal_handlers.append(lambda name, task_id: signals.append((name, task_id)))
    version = version_of(factory, task_id)
    response = decide(client, task_id, "approve_spec", version, "approve-ready")
    assert response.status_code == 200
    decision = response.json()
    assert decision["decision"] == "approve_spec"
    assert decision["task_id"] == task_id
    assert decision["release_id"] is None
    assert decision["expected_version"] == version
    task = factory.store.get_task(task_id)
    assert task.status == TaskStatus.developing
    assert task.version == version + 1
    events = factory.store.events_after(task_id, 0)
    assert [event.type for event in events][-2:] == ["decision_recorded", "status_changed"]
    assert events[-2].payload == {
        "decision": "approve_spec",
        "decision_id": decision["decision_id"],
        "participant_id": decision["participant_id"],
        "participant_name": "Мария",
    }
    assert decision["participant_name"] == "Мария"
    assert signals == [(SIGNAL_DECISION_RECORDED, task_id)]


def test_decision_not_allowed_in_status(factory, owner):
    client, _, task_id = owner
    response = decide(client, task_id, "retry", version_of(factory, task_id), "retry-early")
    assert response.status_code == 409
    assert response.json()["code"] == "decision_not_allowed"


def test_retry_keeps_usage_and_resets_fix_cycles(factory, owner):
    client, _, task_id = owner
    factory.set_task(task_id, status="needs_attention", model_calls=12, fix_cycles=2, input_tokens=500)
    response = decide(client, task_id, "retry", version_of(factory, task_id), "retry-needs")
    assert response.status_code == 200
    task = factory.store.get_task(task_id)
    assert task.status == TaskStatus.awaiting_spec_approval
    assert (task.usage.model_calls, task.fix_cycles, task.usage.input_tokens) == (12, 0, 500)


def test_retry_with_exhausted_budget_is_not_allowed(factory, owner):
    client, _, task_id = owner
    factory.set_task(task_id, status="failed", model_calls=30)
    response = decide(client, task_id, "retry", version_of(factory, task_id), "retry-broke")
    assert response.status_code == 409
    assert response.json()["code"] == "decision_not_allowed"


def test_retry_of_backend_task_uses_its_limit(factory):
    client, me = factory.login("Мария")
    outcome = IntakeOutcome(True, None, change_class=ChangeClass.backend_api)
    task_id = factory.store.create_task(me["id"], "Поле в ответе API.", outcome).id
    assert factory.store.get_task(task_id).usage.model_calls_limit == 60
    factory.set_task(task_id, status="needs_attention", model_calls=30)
    assert decide(client, task_id, "retry", version_of(factory, task_id), "retry-backend").status_code == 200
    factory.set_task(task_id, status="needs_attention", model_calls=60)
    response = decide(client, task_id, "retry", version_of(factory, task_id), "retry-backend-broke")
    assert response.status_code == 409
    assert response.json()["code"] == "decision_not_allowed"


@pytest.mark.parametrize("kind", ["checks_failed", "pr_rejected"])
def test_retry_after_final_release_failure_is_not_allowed(factory, owner, kind):
    client, _, task_id = owner
    factory.set_task(task_id, status="failed", failure_kind=kind)
    response = decide(client, task_id, "retry", version_of(factory, task_id), f"retry-{kind}")
    assert response.status_code == 409
    assert response.json()["code"] == "decision_not_allowed"
    assert ("после публикации отката фабрика начнёт доработку" in response.json()["message"]) == (kind == "checks_failed")


def test_retry_without_release_operations_returns_to_queue(factory, owner):
    client, _, task_id = owner
    factory.set_task(task_id, status="needs_attention")
    assert decide(client, task_id, "retry", version_of(factory, task_id), "retry-graph").status_code == 200
    assert factory.store.get_task(task_id).status == TaskStatus.awaiting_spec_approval


def test_retry_with_pushed_head_returns_to_integration(factory, owner):
    client, _, task_id = owner
    factory.set_task(task_id, status="needs_attention", head_sha="a" * 40)
    assert decide(client, task_id, "retry", version_of(factory, task_id), "retry-pushed").status_code == 200
    assert factory.store.get_task(task_id).status == TaskStatus.awaiting_integration


def test_other_participant_retries_only_after_integration_started(factory, owner):
    _, _, task_id = owner
    first, _ = factory.login("Админ")
    second, them = factory.login("Иван")
    factory.set_task(task_id, status="needs_attention")
    for client, key in ((first, "first-retry-graph"), (second, "second-retry-graph")):
        response = decide(client, task_id, "retry", version_of(factory, task_id), key)
        assert response.status_code == 403
        assert response.json()["code"] == "forbidden_not_owner"
    factory.set_task(task_id, head_sha="a" * 40)
    for decision in ("cancel", "approve_spec"):
        response = decide(second, task_id, decision, version_of(factory, task_id), f"second-{decision}-pushed")
        assert response.status_code == 403
        assert response.json()["code"] == "forbidden_not_owner"
    response = decide(second, task_id, "retry", version_of(factory, task_id) - 1, "second-retry-stale")
    assert response.status_code == 409
    assert response.json()["code"] == "version_mismatch"
    response = decide(second, task_id, "retry", version_of(factory, task_id), "second-retry-pushed")
    assert response.status_code == 200
    assert (response.json()["participant_id"], response.json()["participant_name"]) == (them["id"], "Иван")
    assert factory.store.get_task(task_id).status == TaskStatus.awaiting_integration


def test_cancel_awaiting_integration(factory, owner):
    client, _, task_id = owner
    factory.set_task(task_id, status="awaiting_integration", pr_number=3)
    assert decide(client, task_id, "cancel", version_of(factory, task_id), "cancel-integration").status_code == 200
    assert factory.store.get_task(task_id).status == TaskStatus.cancelled


def test_cancel_queued_task(factory):
    client, me = factory.login()
    for _ in range(3):
        factory.queued_task(me["id"])
    factory.store.promote_queue()
    task_id = factory.queued_task(me["id"])
    response = decide(client, task_id, "cancel", version_of(factory, task_id), "cancel-queued")
    assert response.status_code == 200
    assert factory.store.get_task(task_id).status == TaskStatus.cancelled
    assert factory.store.slots_used() == 3


def test_replay_returns_same_decision_without_reapplying(factory, owner):
    client, _, task_id = owner
    version = version_of(factory, task_id)
    first = decide(client, task_id, "cancel", version, "cancel-replay")
    second = decide(client, task_id, "cancel", version, "cancel-replay")
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert version_of(factory, task_id) == version + 1
    events = factory.store.events_after(task_id, 0)
    assert [event.type for event in events].count("decision_recorded") == 1


def test_same_key_with_other_body_conflicts(factory, owner):
    client, me, task_id = owner
    version = version_of(factory, task_id)
    assert decide(client, task_id, "cancel", version, "shared-key-1").status_code == 200
    response = decide(client, task_id, "cancel", version + 1, "shared-key-1")
    assert response.status_code == 409
    assert response.json()["code"] == "idempotency_conflict"

    other_id = factory.queued_task(me["id"])
    response = decide(client, other_id, "cancel", version_of(factory, other_id), "shared-key-1")
    assert response.status_code == 409
    assert response.json()["code"] == "idempotency_conflict"


def test_replay_on_foreign_task_is_forbidden(factory, owner):
    client, _, task_id = owner
    stranger, _ = factory.login("Иван")
    version = version_of(factory, task_id)
    accepted = decide(client, task_id, "cancel", version, "cancel-owner").json()
    response = decide(stranger, task_id, "cancel", version, "cancel-owner")
    assert response.status_code == 403
    assert accepted["decision_id"] not in response.text


def test_missing_task_is_not_found(factory):
    client, _ = factory.login()
    response = decide(client, "tsk_missing", "cancel", 1, "missing-key")
    assert response.status_code == 404


def recorded(factory, task_id):
    with factory.store.db.connection() as conn:
        decisions = conn.fetchall("SELECT id FROM decisions WHERE object_id = :id", {"id": task_id})
    events = [event for event in factory.store.events_after(task_id, 0) if event.type == "decision_recorded"]
    return [row["id"] for row in decisions], [event.payload["decision_id"] for event in events]


def test_replay_of_foreign_retry_survives_changed_state(factory, owner):
    client, _, task_id = owner
    other, them = factory.login("Иван")
    factory.set_task(task_id, status="needs_attention", head_sha="a" * 40)
    version = version_of(factory, task_id)
    first = decide(other, task_id, "retry", version, "foreign-retry")
    assert first.status_code == 200
    assert factory.store.get_task(task_id).status == TaskStatus.awaiting_integration
    again = decide(other, task_id, "retry", version, "foreign-retry")
    assert again.status_code == 200
    assert again.json() == first.json()
    changed = decide(other, task_id, "retry", version + 1, "foreign-retry")
    assert (changed.status_code, changed.json()["code"]) == (409, "idempotency_conflict")
    taken = decide(client, task_id, "retry", version, "foreign-retry")
    assert (taken.status_code, taken.json()["code"]) == (409, "version_mismatch")
    assert first.json()["decision_id"] not in taken.text
    assert recorded(factory, task_id) == ([first.json()["decision_id"]], [first.json()["decision_id"]])


@pytest.mark.parametrize("foreign", [False, True])
def test_concurrent_identical_requests_give_one_decision_and_event(factory, owner, foreign):
    client, _, task_id = owner
    if foreign:
        client, _ = factory.login("Иван")
        factory.set_task(task_id, status="needs_attention", head_sha="a" * 40)
    decision = "retry" if foreign else "cancel"
    version = version_of(factory, task_id)
    barrier = threading.Barrier(4)
    responses = []

    def send():
        barrier.wait()
        responses.append(decide(client, task_id, decision, version, f"parallel-{decision}"))

    threads = [threading.Thread(target=send) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [response.status_code for response in responses] == [200] * 4
    assert len({response.json()["decision_id"] for response in responses}) == 1
    decision_id = responses[0].json()["decision_id"]
    assert recorded(factory, task_id) == ([decision_id], [decision_id])
    assert version_of(factory, task_id) == version + 1


def test_both_participants_see_tasks_events_and_authors(factory):
    maria, me = factory.login("Мария")
    ivan, him = factory.login("Иван")
    task = factory.post_task(maria).json()
    factory.set_task(task["id"], spec=json.dumps(SPEC))
    version = version_of(factory, task["id"])
    approved = decide(maria, task["id"], "approve_spec", version, "approve-authors").json()
    expected = {
        "decision_id": approved["decision_id"], "decision": "approve_spec", "participant_id": me["id"],
        "participant_name": "Мария", "recorded_at": approved["recorded_at"],
    }
    journals = []
    for client in (maria, ivan):
        listed = {item["id"]: item for item in client.get("/api/tasks").json()}[task["id"]]
        single = client.get(f"/api/tasks/{task['id']}").json()
        for item in (listed, single):
            assert (item["owner_id"], item["owner_name"], item["created_at"]) == (me["id"], "Мария", task["created_at"])
            assert item["decisions"] == [expected]
        with client.stream("GET", f"/api/tasks/{task['id']}/events") as response:
            lines = response.iter_lines()
            payloads = []
            for line in lines:
                if line.startswith("data: "):
                    payloads.append(json.loads(line[len("data: "):]))
                    if payloads[-1]["type"] == "decision_recorded":
                        break
        journals.append(payloads)
    assert journals[0] == journals[1]
    assert journals[0][-1]["payload"]["participant_name"] == "Мария"
    assert him["id"] != me["id"]


def test_decisions_of_code_participants_keep_names(factory):
    with factory.store.db.transaction() as conn:
        conn.execute(
            "INSERT INTO participants (id, display_name, role, created_at) "
            "VALUES ('prt_old', 'Мария (код)', 'participant', '2026-10-23T09:00:00.000000Z')"
        )
    task_id = factory.queued_task("prt_old")
    with factory.store.db.transaction() as conn:
        conn.execute(
            "INSERT INTO decisions (id, participant_id, idempotency_key, operation, object_id, request_hash, decision, "
            "expected_version, recorded_at) VALUES ('dec_old', 'prt_old', 'old-key-1', 'task_decision', :task, 'h', "
            "'cancel', 1, '2026-10-23T09:05:00.000000Z')",
            {"task": task_id},
        )
    client, _ = factory.login("Мария")
    task = client.get(f"/api/tasks/{task_id}").json()
    assert (task["owner_name"], task["decisions"][0]["participant_name"]) == ("Мария (код)", "Мария (код)")
    assert task["decisions"][0]["recorded_at"] == "2026-10-23T09:05:00Z"
