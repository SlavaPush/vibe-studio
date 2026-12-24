import secrets
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from access.tests import test_registry as registry
from apps.qa.runner import agent, attempt, checks, queue, research, sandbox, worker
from conftest import add_scenario


@pytest.fixture
def factory(db):
    db.execute(sql.SQL("ALTER ROLE factory LOGIN PASSWORD {}").format(sql.Literal(registry.PASSWORDS["factory"])))
    yield lambda: registry.request_release("rel_" + secrets.token_hex(8))
    db.execute("ALTER ROLE factory NOLOGIN")


def holder(control):
    row = control.execute("SELECT kind, object_id FROM environments.stage_queue() WHERE state = 'held'").fetchone()
    return row and (row["kind"], row["object_id"])


@pytest.fixture
def control(db):
    db.execute("TRUNCATE environments.stage_requests")
    db.execute("UPDATE qa.runner SET heartbeat = NULL")
    with registry.connect("qa_runner") as conn:
        conn.row_factory = dict_row
        yield conn
    db.execute("TRUNCATE environments.stage_requests")
    db.execute("UPDATE qa.runner SET heartbeat = NULL")


def read(user, run_id):
    return user.request("GET", f"/api/runs/{run_id}")


def cancel(user, run_id, version):
    return user.request("POST", f"/api/runs/{run_id}/cancel", {
        "expected_version": version, "idempotency_key": secrets.token_hex(8),
    })


def passed(work, instance="process"):
    return {
        "result": "passed", "reasons": [], "cleanup_errors": [],
        "image": {"id": "sha256:" + "a" * 64}, "playwright": "1.64", "chromium": "148",
        "versions": [{"time": checks.now(), "phase": phase, "instance": instance, "commit": work.target["commit_sha"]}
                     for phase in ("before", "during", "after")],
    }


def failed(work, instance="process"):
    return passed(work, instance) | {
        "result": "failed", "reasons": [{"result": "failed", "reason": "тест не прошёл"}],
        "details": {"category": "assertion", "assertion_id": "a6", "expected": "Модель", "actual": "Авто",
                    "steps": ["Обновить вкладку"]},
    }


def attempts(db, run_id):
    return db.execute("""
        SELECT scenario_id, number, status, result, reasons FROM qa.attempts WHERE run_id = %s ORDER BY lease_no
    """, (run_id,)).fetchall()


def wait_for(condition):
    start = time.monotonic()
    while not condition():
        assert time.monotonic() - start < 10
        time.sleep(0.05)


@contextmanager
def running(monkeypatch, execute):
    shutdown = threading.Event()
    monkeypatch.setattr(attempt, "recover", lambda conn: [])
    monkeypatch.setattr(research, "recover", lambda conn: [])
    monkeypatch.setattr(agent, "recover", lambda conn: [])
    monkeypatch.setattr(worker, "execute", execute)
    with registry.connect("qa_runner") as conn, ThreadPoolExecutor(1) as pool:
        future = pool.submit(worker.serve, conn, None, shutdown)
        try:
            yield
        finally:
            shutdown.set()
            future.result(timeout=10)
            sandbox.stop.clear()


def test_fifo_and_overview(control, user, db, monkeypatch):
    add_scenario(db, "login")
    first = user.create(scenario_ids=["login"])["first_run_id"]
    second = user.create(environment="prod", version_no=1)["first_run_id"]
    log = []
    resume = threading.Event()

    def execute(conn, work):
        assert not sandbox.stop.is_set()
        log.append((work.lease.run_id, work.scenario))
        assert resume.wait(8)
        return passed(work)

    def overview():
        return user.request("GET", "/api/overview")

    assert overview()["runner"] == "offline"
    assert [item["object_id"] for item in overview()["queue"]] == [first, second]
    with running(monkeypatch, execute):
        wait_for(lambda: log)
        try:
            with registry.connect("qa_runner") as other, pytest.raises(checks.Blocked), worker.exclusive(other):
                pytest.fail("два исполнителя получили браузер")
            status = overview()
            assert status["runner"] == "busy"
            assert status["queue"] == [{"kind": "run", "object_id": second, "initiator": user.me["display_name"],
                                        "waiting_for": "browser"}]
            assert status["stage_holder"] == {"kind": "run", "object_id": first, "initiator": user.me["display_name"],
                                               "waiting_for": None}
            assert log == [(first, "smoke")]
            assert db.execute("SELECT count(*) FROM qa.attempts WHERE status = 'running'").fetchone() == (1,)
        finally:
            resume.set()
        wait_for(lambda: read(user, second)["status"] == "finished")
        assert overview()["runner"] == "idle"
        assert not overview()["queue"] and overview()["stage_holder"] is None
    assert log == [(first, "smoke"), (first, "login"), (second, "smoke")]
    assert overview()["runner"] == "offline"
    for run_id, count in ((first, 2), (second, 1)):
        run = read(user, run_id)
        assert run["version"] == 3 and run["conclusion"] == "pass"
        assert run["started_at"] <= run["finished_at"] and run["image"] and run["chromium"] and run["playwright"]
        assert len(run["observations"]) == count * 3 and run["observations"][0]["at"].endswith("Z")
    assert db.execute("SELECT count(DISTINCT lease_no) FROM qa.attempts").fetchone() == (3,)
    db.execute("UPDATE qa.runner SET heartbeat = now() - interval '11 seconds'")
    assert overview()["runner"] == "offline"


def test_stage_wait_and_cancel(control, user, db):
    db.execute("""
        INSERT INTO environments.stage_requests (kind, object_id, initiator, state)
        VALUES ('release', 'rel_1', 'Фабрика', 'held')
    """)
    waiting = user.create()["first_run_id"]
    demo = user.create(environment="prod", version_no=1)["first_run_id"]
    queued = user.create()["first_run_id"]
    work = queue.claim(control)
    assert work.lease.run_id == demo
    status = user.request("GET", "/api/overview")
    assert status["stage_holder"] == {"kind": "release", "object_id": "rel_1", "initiator": "Фабрика", "waiting_for": None}
    assert [(item["object_id"], item["waiting_for"]) for item in status["queue"]] == [
        (waiting, "stage"), (queued, "browser"),
    ]
    assert cancel(user, queued, 1)["status"] == "cancelled"
    assert cancel(user, waiting, 2)["status"] == "waiting_environment"
    assert cancel(user, demo, 2)["status"] == "running"
    assert db.execute("SELECT lease_until FROM qa.attempts").fetchone() == (None,)
    assert not queue.renew(control, work)
    with pytest.raises(queue.LostLease):
        queue.complete(control, work, passed(work))
    queue.check_pending(control)
    assert queue.cancel_cleaned(control, work)
    for run_id, version in ((queued, 3), (waiting, 4), (demo, 4)):
        run = read(user, run_id)
        assert run["status"] == "cancelled" and run["version"] == version
        assert run["reasons"] == ["user_cancelled"] and run["conclusion"] is None
    assert db.execute("SELECT kind FROM environments.stage_requests WHERE state <> 'released'").fetchall() == [("release",)]
    assert db.execute("""
        SELECT type, status FROM qa.events WHERE task_id = %s ORDER BY seq DESC LIMIT 3
    """, (read(user, demo)["task_id"],)).fetchall() == [
        ("run_changed", "cancelled"), ("attempt_changed", "cancelled"), ("cancel_requested", "running"),
    ]


@pytest.mark.parametrize("actions,reason", [
    (["suspend"], "access_suspended"), (["revoke"], "access_revoked"), (["suspend", "resume"], "access_suspended"),
])
def test_periodic_access(control, user, clients, monkeypatch, actions, reason):
    other = clients().login()
    first = user.create()["first_run_id"]
    second = user.create()["first_run_id"]
    third = other.create()["first_run_id"]
    started = threading.Event()

    def execute(conn, work):
        assert not sandbox.stop.is_set()
        if work.lease.run_id == first:
            started.set()
            assert sandbox.stop.wait(9)
        else:
            assert work.lease.run_id == third
        return passed(work)

    with running(monkeypatch, execute):
        assert started.wait(5)
        for action in actions:
            assert registry.set_state(user.credentials["login"], action) == "ok"
        wait_for(lambda: read(other, third)["status"] == "finished")
        assert read(other, third)["conclusion"] == "pass"
        for run_id in (first, second):
            run = read(other, run_id)
            assert run["status"] == "cancelled" and run["conclusion"] is None
            assert run["cancel"]["actor"] is None and run["reasons"] == [reason]


def test_lease_and_recovery(control, user, db):
    first, second = [user.create()["first_run_id"] for _ in range(2)]
    work = queue.claim(control)

    def deadlines():
        return db.execute("""
            SELECT a.lease_until, s.lease_until FROM qa.attempts a JOIN environments.stage_requests s
            ON a.run_id = s.object_id WHERE s.state = 'held'
        """).fetchone()

    before = deadlines()
    assert queue.renew(control, work)
    assert all(old < new for old, new in zip(before, deadlines()))
    events = db.execute("SELECT count(*) FROM qa.events").fetchone()
    wrong = replace(work, lease=replace(work.lease, number=work.lease.number + 1))
    for stale in (wrong, work):
        if stale == work:
            db.execute("UPDATE qa.attempts SET lease_until = now()")
            db.execute("UPDATE environments.stage_requests SET lease_until = now()")
        assert not queue.renew(control, stale)
        with pytest.raises(queue.LostLease):
            queue.complete(control, stale, passed(stale))
        assert db.execute("SELECT count(*) FROM qa.events").fetchone() == events
        assert read(user, first)["status"] == "running" and read(user, first)["image"] is None
    queue.check_pending(control, recovering=True)
    assert read(user, first)["conclusion"] == "blocked"
    assert read(user, first)["reasons"] == ["interrupted", "retry_missing"]
    next_work = queue.claim(control)
    assert next_work.lease.run_id == second and next_work.lease.number != work.lease.number
    with pytest.raises(queue.LostLease):
        queue.complete(control, work, passed(work))
    queue.complete(control, next_work, passed(next_work))
    assert read(user, second)["conclusion"] == "pass"
    assert read(user, first)["conclusion"] == "blocked"


def test_concurrent_stage(control):
    barrier = threading.Barrier(2)

    def take(run):
        barrier.wait(5)
        return registry.run("qa_runner", "SELECT environments.take_stage(%s, 'Автор')", (run,))[0][0]

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(take, ("run_a", "run_b"))) == [False, True]
    first, second = control.execute("SELECT * FROM environments.stage_queue() ORDER BY request_no").fetchall()
    assert (first["state"], second["state"]) == ("held", "waiting")
    control.execute("SELECT environments.release_stage(%s)", (first["object_id"],))
    assert not control.execute("SELECT environments.take_stage('run_c', 'Автор') AS ok").fetchone()["ok"]
    assert control.execute("SELECT environments.take_stage(%s, 'Автор') AS ok", (second["object_id"],)).fetchone()["ok"]


def test_waiting_survives_restart_and_claim_checks_access(control, user, clients, db):
    other = clients().login()
    db.execute("""
        INSERT INTO environments.stage_requests (kind, object_id, initiator, state)
        VALUES ('rollback', 'rel_1', 'Фабрика', 'held')
    """)
    first = user.create()["first_run_id"]
    second = other.create()["first_run_id"]
    assert queue.claim(control) is None
    queue.check_pending(control, recovering=True)
    assert [r["object_id"] for r in control.execute("SELECT * FROM environments.stage_queue() ORDER BY request_no")] == [
        "rel_1", first, second,
    ]
    for action in ("suspend", "resume"):
        assert registry.set_state(user.credentials["login"], action) == "ok"
    db.execute("UPDATE environments.stage_requests SET state = 'released' WHERE kind = 'rollback'")
    work = queue.claim(control)
    assert work.lease.run_id == second
    assert read(other, first)["reasons"] == ["access_suspended"]
    assert read(other, second)["version"] == 3
    queue.complete(control, work, passed(work))
    assert read(other, second)["version"] == 4


def test_no_access_record_or_registry_error(control, user, clients, db):
    observer = clients().login()
    run = user.create()["first_run_id"]
    db.execute("REVOKE EXECUTE ON FUNCTION access.account_status(uuid) FROM qa_runner")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            queue.claim(control)
        assert read(observer, run)["status"] == "queued" and read(observer, run)["cancel"] is None
    finally:
        db.execute("GRANT EXECUTE ON FUNCTION access.account_status(uuid) TO qa_runner")
    db.execute("UPDATE qa.profiles SET account_id = gen_random_uuid() WHERE id = %s", (user.me["id"],))
    assert queue.claim(control) is None
    assert read(observer, run)["reasons"] == ["access_revoked"]


def test_scenario_set_and_latest_results(control, user, db):
    for scenario in ("auth-session", "login", "model-catalog"):
        add_scenario(db, scenario)
    db.execute("UPDATE qa.saved_scenarios SET file_sha256 = encode(sha256(scenario_id::bytea), 'hex')")
    files = dict(db.execute("SELECT scenario_id, file_sha256 FROM qa.saved_scenarios").fetchall())

    def finish(result):
        works = []
        work = queue.claim(control)
        while work:
            works.append(work)
            work = queue.complete(control, work, result(work))
        return works

    def latest():
        return {item["scenario_id"]: item["latest"] for item in user.request("GET", "/api/overview")["saved"]}

    def shown(task, result):
        run = read(user, task["first_run_id"])
        return {"environment": task["target"]["environment"], "task_id": task["id"], "run_id": run["id"],
                "finished_at": run["finished_at"], "result": result}

    assert set(map(len, latest().values())) == {0}
    stage = user.create(scenario_ids=["smoke", "model-catalog", "auth-session"])
    assert latest()["smoke"] == []
    works = finish(lambda work: (failed if work.scenario == "model-catalog" else passed)(work))
    names = [work.scenario for work in works]
    assert names[0] == "smoke" and sorted(names) == ["auth-session", "model-catalog", "model-catalog", "smoke"]
    assert all(work.lease.file_sha256 == files[work.scenario] for work in works[1:])
    run = read(user, stage["first_run_id"])
    report = user.request("GET", f"/api/runs/{run['id']}/report")
    results = {item["scenario_id"]: item["result"] for item in report["results"]}
    assert run["conclusion"] == "fail"
    assert results == {"smoke": "passed", "auth-session": "passed", "model-catalog": "failed"}
    assert latest() == {"login": []} | {name: [shown(stage, result)] for name, result in results.items()}

    prod = user.create(scenario_ids=["model-catalog"], environment="prod", version_no=1)
    finish(passed)
    assert latest() == {
        "login": [], "auth-session": [shown(stage, "passed")],
        "model-catalog": [shown(stage, "failed"), shown(prod, "passed")],
        "smoke": [shown(stage, "passed"), shown(prod, "passed")],
    }
    before = latest()
    cancelled = user.create(scenario_ids=["login", "model-catalog"])
    assert latest() == before
    cancel(user, cancelled["first_run_id"], 1)
    assert latest() == before
    again = user.create(scenario_ids=["login", "model-catalog"])
    finish(passed)
    assert latest()["model-catalog"] == [shown(again, "passed"), shown(prod, "passed")]
    assert latest()["login"] == [shown(again, "passed")] and latest()["auth-session"] == before["auth-session"]


def test_repeat_and_version_change(control, user, clients, db):
    add_scenario(db, "login")
    first = user.create(scenario_ids=["login"])["first_run_id"]
    work = queue.claim(control)
    login = queue.complete(control, work, passed(work))
    queue.complete(control, login, passed(login, "restarted"))
    assert read(user, first)["conclusion"] == "stale"
    other = clients().login()
    repeated = other.request("POST", f"/api/runs/{first}/repeat", {
        "expected_version": 3, "idempotency_key": secrets.token_hex(8), "environment": "stage", "version_no": 2,
    }, status=201)
    assert registry.set_state(user.credentials["login"], "revoke") == "ok"
    work = queue.claim(control)
    assert work.lease.run_id == repeated["id"] and work.lease.image == repeated["image"]
    for action in ("suspend", "resume"):
        assert registry.set_state(other.credentials["login"], action) == "ok"
    queue.check_pending(control, recovering=True)
    assert other.login()
    assert read(other, first)["conclusion"] == "stale"
    assert read(other, repeated["id"])["reasons"] == ["access_suspended"]


def test_cancel_during_second_attempt(control, user, db, monkeypatch):
    run_id = user.create()["first_run_id"]
    calls = []
    second = threading.Event()

    def execute(conn, work):
        assert not sandbox.stop.is_set()
        calls.append(work.lease.attempt_id)
        if len(calls) == 2:
            second.set()
            assert sandbox.stop.wait(9)
        return failed(work)

    with running(monkeypatch, execute):
        assert second.wait(8)
        run = read(user, run_id)
        report = user.request("GET", f"/api/runs/{run_id}/report")
        assert run["status"] == "running" and "retry_missing" not in run["reasons"]
        assert report["results"] == [] and [item["status"] for item in report["attempts"]] == ["finished", "running"]
        cancel(user, run_id, run["version"])
        wait_for(lambda: read(user, run_id)["status"] == "cancelled")
    assert len(set(calls)) == 2
    run = read(user, run_id)
    assert (run["conclusion"], run["reasons"]) == (None, ["user_cancelled"])
    assert [row[:4] for row in attempts(db, run_id)] == [("smoke", 1, "finished", "failed"),
                                                        ("smoke", 2, "cancelled", None)]
    assert db.execute("""
        SELECT count(*) FROM qa.events WHERE object_id = %s AND type = 'cancel_requested'
    """, (run_id,)).fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM environments.stage_requests WHERE state <> 'released'").fetchone() == (0,)
    assert user.request("GET", f"/api/runs/{run_id}/report")["results"] == []


def test_recovery_during_second_attempt(control, user, db):
    run_id = user.create()["first_run_id"]
    work = queue.claim(control)
    retry = queue.complete(control, work, failed(work))
    assert retry.scenario == "smoke" and retry.lease.number > work.lease.number
    queue.check_pending(control, recovering=True)
    run = read(user, run_id)
    assert (run["status"], run["conclusion"]) == ("finished", "blocked")
    assert run["reasons"] == ["Тест не пройден.", "interrupted"]
    assert [row[:4] for row in attempts(db, run_id)] == [("smoke", 1, "finished", "failed"),
                                                        ("smoke", 2, "finished", "blocked")]
    result, = user.request("GET", f"/api/runs/{run_id}/report")["results"]
    assert (result["result"], result["category"], result["flaky"]) == ("blocked", "environment", True)
    assert result["reasons"] == run["reasons"]
    with pytest.raises(queue.LostLease):
        queue.complete(control, retry, failed(retry))
    queue.check_pending(control, recovering=True)
    assert read(user, run_id) == run
    assert db.execute("SELECT count(*) FROM environments.stage_requests WHERE state <> 'released'").fetchone() == (0,)


def test_attempt_cleanup_before_stage_release(control, user, db, factory, monkeypatch):
    run_id = user.create()["first_run_id"]
    work = queue.claim(control)
    release = factory()
    seen, results = [], [["контейнер не удалён"], []]

    def cleanup(*ident):
        seen.append(holder(control))
        return ["контейнер не удалён"]

    def recover(conn):
        seen.append(holder(control))
        return results.pop(0)

    monkeypatch.setattr(sandbox, "cleanup", cleanup)
    monkeypatch.setattr(attempt, "recover", recover)
    monkeypatch.setattr(research, "recover", lambda conn: [])
    future = Future()
    future.set_result(passed(work) | {"cleanup_errors": ["контейнер не удалён"]})
    with pytest.raises(checks.Blocked):
        worker.complete(control, control, work, future, threading.Event())
    assert holder(control) == ("run", run_id) and not registry.take_release(release)
    db.execute("UPDATE qa.attempts SET lease_until = clock_timestamp()")
    db.execute("UPDATE environments.stage_requests SET lease_until = clock_timestamp() WHERE state = 'held'")
    assert not registry.take_release(release)
    with pytest.raises(checks.Blocked):
        worker.recover(control, control, threading.Event())
    assert holder(control) == ("run", run_id) and not registry.take_release(release)
    assert read(user, run_id)["status"] == "running"
    worker.recover(control, control, threading.Event())
    assert seen == [("run", run_id)] * 3
    assert read(user, run_id)["conclusion"] == "blocked"
    assert registry.take_release(release)


def test_research_cleanup_before_stage_release(control, user, db, factory, monkeypatch, tmp_path):
    task_id, target = db.execute(
        "SELECT task_id, target FROM qa.runs WHERE id = %s", (user.create()["first_run_id"],)
    ).fetchone()
    request = control.execute("SELECT environments.request_research(%s, 'Автор') AS n", (task_id,)).fetchone()["n"]
    assert control.execute("SELECT environments.take_research(%s) AS ok", (request,)).fetchone()["ok"]
    research_id = "rsh_" + secrets.token_hex(12)
    lease_no = control.execute("""
        INSERT INTO qa.researches (id, task_id, plan_version, environment, target)
        VALUES (%s, %s, 1, 'stage', %s) RETURNING lease_no
    """, (research_id, task_id, Jsonb(target))).fetchone()["lease_no"]
    control.execute("UPDATE qa.researches SET status = 'running', stage_request = %s WHERE id = %s",
                    (request, research_id))
    release = factory()
    seen, results = [], [["контейнер не удалён"] for _ in range(3)] + [[]]

    def cleanup(ident):
        assert ident == research_id
        seen.append(holder(control))
        return results.pop(0)

    monkeypatch.setattr(research, "RESEARCHES", tmp_path)
    monkeypatch.setattr(research, "make_opener", lambda ca: None)
    monkeypatch.setattr(sandbox, "cleanup", cleanup)
    item = research.Research(research_id, task_id, 1, lease_no, "stage", target, "c" * 40, request, "Автор",
                             frozenset(), frozenset(), held=True)
    done = research.execute(control, item, [], None, stop=threading.Event())
    assert (done["status"], done["written"]) == ("lost", False)
    assert holder(control) == ("research", task_id) and not registry.take_release(release)
    db.execute("UPDATE qa.researches SET lease_until = clock_timestamp()")
    db.execute("UPDATE environments.stage_requests SET lease_until = clock_timestamp() WHERE state = 'held'")
    assert research.recover(control) == ["контейнер не удалён"]
    assert holder(control) == ("research", task_id) and not registry.take_release(release)
    assert research.recover(control) == []
    assert seen == [("research", task_id)] * 4
    assert db.execute("SELECT status, outcome FROM qa.researches WHERE id = %s", (research_id,)).fetchone() == (
        "finished", "interrupted")
    assert registry.take_release(release)
