import threading

import pytest
from conftest import pr_review_answer
from test_pr_review import checked, reviews
from test_release_queue import Crash, admit, drive_revert, finish_revert, publish, published, q, reworked  # noqa: F401
from test_release_worker import drive, setup  # noqa: F401

from app.release import task_carrier
from app.schemas import FailureKind, TaskEventType, TaskStatus
from app.tasks import REWORK_DEFERRED
from app.work_access import LOST, AccessWatch

pytestmark = pytest.mark.pg

COMMENT = "Кнопка «Выйти» ломает вход"
CONTEXT = {"source": "verify_failed", "release_id": "rel_x", "owner_id": "rel_x", "merge_sha": "c" * 40}


def login_of(factory, participant_id):
    with factory.store.db.connection() as conn:
        account_id = conn.fetchone("SELECT account_id FROM participants WHERE id = :id", {"id": participant_id})["account_id"]
    return factory.registry.accounts[account_id]["login"]


def rework_events(store, task_id):
    return [
        event.payload for event in store.events_after(task_id, 0, 1000)
        if event.type == TaskEventType.role_finished and event.payload.get("step") == "rework"
    ]


def rolled_back(q):
    sha = q.push("apps/chat/web/src/A.tsx", "export const a = 1\n")
    release = q.candidate(sha)
    admit(q, sha, task_id=release.task_id)
    worker = published(q, release)
    assert q.decide(release.id, "rollback", "manual-suspension", reason=COMMENT).status_code == 200
    return worker, release


def finish_rollback(q, worker, release):
    q.settle(worker)
    q.render.set("dep-3", "live")
    q.settle(worker)
    assert q.release(release.id).status == "rolled_back"
    drive_revert(q, worker)
    return finish_revert(q, worker, release)


def failed_task(factory):
    login, _ = factory.admin.create()
    _, me = factory.sign_in(login)
    task_id = factory.queued_task(me["id"])
    factory.set_task(task_id, status="failed", failure_kind="verify_failed", merge_sha="c" * 40)
    return login, task_id


def test_revoke_during_rollback_finishes_rollback_without_rework(q):
    worker, release = rolled_back(q)
    q.factory.admin.set_state(login_of(q.factory, q.me["id"]), "revoke")
    candidate = finish_rollback(q, worker, release)
    task = q.task(release.task_id)
    assert (task.status, task.failure_kind) == (TaskStatus.failed, FailureKind.rolled_back)
    publish(q, worker, candidate)
    assert q.state()["release_blocked_by"] is None
    task = q.task(release.task_id)
    assert (task.status, task.rework_count) == (TaskStatus.failed, 0)
    assert q.events(task.id, TaskEventType.rework_started) == []
    assert rework_events(q.store, task.id) == [
        {"step": "rework", "outcome": "error", "summary": f"Доработка не начата: {LOST['revoked']}."}
    ]
    with q.store.db.locked_transaction() as conn:
        worker.queue._rework_in(conn, q.release(release.id))
    assert len(rework_events(q.store, task.id)) == 1 and q.events(task.id, TaskEventType.rework_started) == []


def test_rework_waits_for_registry_and_starts_after_check(q):
    worker, release = rolled_back(q)
    candidate = finish_rollback(q, worker, release)
    q.settle(worker)
    q.factory.registry.down = True
    try:
        publish(q, worker, candidate)
        assert [row["state"] for row in q.factory.registry.stage if row["object_id"] == candidate.id] == ["held"]
    finally:
        q.factory.registry.down = False
    q.settle(worker)
    assert [row["state"] for row in q.factory.registry.stage if row["object_id"] == candidate.id] == ["released"]
    task = q.task(release.task_id)
    assert (task.status, task.rework_count) == (TaskStatus.failed, 0)
    assert rework_events(q.store, task.id) == [{"step": "rework", "outcome": "blocked", "summary": REWORK_DEFERRED}]
    assert [item for item, _ in q.store.deferred_reworks()] == [task.id]
    assert AccessWatch(q.settings, q.store).resume_reworks() == [task.id]
    started = reworked(q, task.id, "rolled_back")
    assert COMMENT in started.payload["reason"]
    assert q.store.deferred_reworks() == []


def test_deferred_rework_after_restart_is_skipped_for_lost_access(q):
    worker, release = rolled_back(q)
    candidate = finish_rollback(q, worker, release)
    q.settle(worker)
    q.factory.registry.down = True
    try:
        publish(q, worker, candidate)
        q.factory.admin.set_state(login_of(q.factory, q.me["id"]), "suspend")
        assert AccessWatch(q.settings, q.store).resume_reworks() == []
    finally:
        q.factory.registry.down = False
    q.worker()
    assert AccessWatch(q.settings, q.store).resume_reworks() == []
    task = q.task(release.task_id)
    assert (task.status, task.rework_count) == (TaskStatus.failed, 0)
    assert [item["outcome"] for item in rework_events(q.store, task.id)] == ["blocked", "error"]
    assert rework_events(q.store, task.id)[-1]["summary"] == f"Доработка не начата: {LOST['suspended']}."
    assert q.store.deferred_reworks() == [] and q.events(task.id, TaskEventType.rework_started) == []


@pytest.mark.parametrize("revoked", [False, True])
def test_concurrent_rework_starts_give_one_result(factory, revoked):
    login, task_id = failed_task(factory)
    store = factory.store
    if revoked:
        factory.admin.set_state(login, "revoke")
    barrier = threading.Barrier(2)

    def start():
        barrier.wait()
        with store.db.locked_transaction() as conn:
            store.rework_in(conn, task_id, "rel_x", CONTEXT, store.access.check(task_id, conn=conn))

    threads = [threading.Thread(target=start) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    started = [event for event in store.events_after(task_id, 0, 100) if event.type == TaskEventType.rework_started]
    assert (len(started), len(rework_events(store, task_id))) == ((0, 1) if revoked else (1, 0))
    assert store.get_task(task_id).status == (TaskStatus.failed if revoked else TaskStatus.queued)


def test_queued_rework_of_lost_author_is_cancelled(factory):
    login, task_id = failed_task(factory)
    store = factory.store
    with store.db.locked_transaction() as conn:
        assert store.rework_in(conn, task_id, "rel_x", CONTEXT, store.access.check(task_id, conn=conn))
    task = store.get_task(task_id)
    assert (task.status, task.merge_sha) == (TaskStatus.queued, "c" * 40)
    factory.admin.set_state(login, "suspend")
    assert AccessWatch(factory.settings, store).sweep() == [task_id]
    assert store.get_task(task_id).status == TaskStatus.cancelled


def test_lost_access_after_review_cancels_before_merge(setup):
    login = login_of(setup.factory, setup.me["id"])

    def approving(call):
        setup.factory.admin.set_state(login, "suspend")
        return pr_review_answer()

    setup.gateway.handlers["pr_reviewer"] = approving
    worker = checked(setup)
    drive(worker, setup.task_id)
    task = setup.task()
    assert (task.status, task.merge_sha) == (TaskStatus.cancelled, None)
    assert task.pr_review.verdict == "approve" and len(reviews(setup)) == 1
    assert setup.fake.merges() == 0 and setup.fake.prs[1]["state"] == "closed"
    assert [row for row in setup.ops() if row["kind"] == "merge_pr"] == []


def test_merge_checks_author_right_before_request(setup):
    worker = checked(setup)
    assert worker.step(setup.task_id)
    task = setup.task()
    assert (task.pr_review.verdict, task.merge_sha) == ("approve", None)
    setup.factory.admin.set_state(login_of(setup.factory, setup.me["id"]), "revoke")
    assert worker._merge(task_carrier(task), task.pr_review) is True
    assert setup.task().status == TaskStatus.cancelled
    assert setup.fake.merges() == 0 and [row for row in setup.ops() if row["kind"] == "merge_pr"] == []
    drive(worker, setup.task_id)
    assert setup.fake.prs[1]["state"] == "closed"


def test_started_merge_is_finished_after_lost_access(setup, monkeypatch):
    worker = checked(setup)
    monkeypatch.setattr(worker.github, "merge_pr", lambda *args: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        drive(worker, setup.task_id)
    monkeypatch.undo()
    assert setup.task().merge_pending is True
    setup.factory.admin.set_state(login_of(setup.factory, setup.me["id"]), "revoke")
    assert AccessWatch(setup.settings, setup.store).sweep() == []
    restarted = setup.worker()
    drive(restarted, setup.task_id)
    assert setup.task().status == TaskStatus.awaiting_integration
    merged = setup.fake.squash(setup.fake.prs[1], setup.head)
    drive(restarted, setup.task_id)
    assert setup.task().merge_sha == merged
    setup.fake.add_push_runs(merged)
    drive(restarted, setup.task_id)
    assert setup.task().status == TaskStatus.awaiting_release
    assert AccessWatch(setup.settings, setup.store).sweep() == []
    assert setup.task().status == TaskStatus.awaiting_release
