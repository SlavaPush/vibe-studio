import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from access.tests import test_registry as registry
from app import actions
from conftest import DEMO_SHA, FILE_SHA, STAGE_SHA, TEST_SHA, add_scenario

CREATE = {
    "kind": "saved", "scenario_ids": ["smoke"], "environment": "stage",
    "test_sha": TEST_SHA, "version_no": 2, "idempotency_key": "create-smoke",
}
CANCEL = {"expected_version": 1, "idempotency_key": "cancel-run"}
REPEAT = {"expected_version": 3, "idempotency_key": "repeat-run", "environment": "prod", "version_no": 1}


def concurrent(request):
    barrier = Barrier(2)

    def send(i):
        barrier.wait(timeout=5)
        return request(i)

    with ThreadPoolExecutor(2) as workers:
        return list(workers.map(send, range(2)))


def test_concurrent_creation_and_replay(user, clients, db):
    def create(index):
        body = CREATE if not index else json.dumps(dict(reversed(CREATE.items())), indent=2).encode()
        with user.connect("POST", "/api/tasks", body) as response:
            return response.status, response.read()

    first, second = concurrent(create)
    assert first == second and first[0] == 201
    task = json.loads(first[1])
    assert user.request("GET", "/api/tasks") == [task]
    assert len(user.request("GET", "/api/runs")) == 1
    for table in ("accepted_actions", "action_log", "plans", "tests"):
        assert db.execute(f"SELECT count(*) FROM qa.{table}").fetchone() == (1,)
    assert db.execute("SELECT type FROM qa.events ORDER BY event_id").fetchall() == [
        ("task_created",), ("plan_changed",), ("test_changed",), ("run_created",),
    ]
    path = "/api/runs/" + task["first_run_id"]
    cancelled = user.request("POST", path + "/cancel", CANCEL)
    assert cancelled["status"] == "cancelled" and cancelled["version"] == 3
    assert cancelled["cancel"]["actor"] == task["author"] and cancelled["reasons"] == ["user_cancelled"]
    assert cancelled["finished_at"] and cancelled["conclusion"] is None
    assert create(0) == first
    assert user.request("POST", path + "/cancel", CANCEL) == cancelled
    assert db.execute("SELECT count(*) FROM qa.events").fetchone() == (6,)
    user.request("POST", "/api/tasks", CREATE | {"version_no": 1}, status=409, error="idempotency_conflict")
    user.request("POST", "/api/runs/run_other/cancel", CANCEL, status=409, error="idempotency_conflict")
    other = clients().login()
    new = other.request("POST", "/api/tasks", CREATE, status=201)
    assert new["id"] != task["id"] and new["author"]["id"] == other.me["id"]
    user.request("POST", path + "/cancel", CANCEL | {"idempotency_key": "second-key"},
                 status=409, error="version_mismatch")
    user.request("POST", path + "/cancel", {"expected_version": 3, "idempotency_key": "second-key"},
                 status=409, error="decision_not_allowed")


def test_shared_task_and_repeat(user, clients, db):
    task = user.create()
    other = clients().login()
    task_path = "/api/tasks/" + task["id"]
    run_path = "/api/runs/" + task["first_run_id"]
    assert other.request("GET", task_path) == task
    plan, = other.request("GET", task_path + "/plans")
    test, = other.request("GET", task_path + "/tests")
    assert plan["status"] == "approved" and plan["approved_by"] == task["author"]
    assert test["status"] == "verified" and test["structure_ok"] and test["review_ok"] is None
    assert plan["version"] == test["plan_version"] == task["plan_version"] == 1
    assert plan["target"] == task["target"] and plan["test_sha"] == TEST_SHA
    run = other.request("GET", run_path)
    assert run["version"] == 1 and run["status"] == "queued" and run["source_run_id"] is None
    assert run["file_sha256"] == test["file_sha256"] == FILE_SHA
    report = other.request("GET", run_path + "/report")
    assert report["attempts"] == report["results"] == report["files"] == []
    assert report["usage"] == {"calls": [], "chat": None, "cost_usd": 0}
    assert user.request("GET", "/api/overview")["queue"][0]["object_id"] == run["id"]
    denied = other.request("POST", run_path + "/cancel", CANCEL | {"expected_version": 2},
                           status=403, error="forbidden_not_initiator")
    assert db.execute("SELECT profile_id, result, reason FROM qa.action_log WHERE operation_id = %s",
                      (denied["operation_id"],)).fetchone() == (other.me["id"], "denied", denied["code"])
    other.request("POST", task_path + "/decisions", CANCEL | {"action": "cancel"}, status=403, error="forbidden_not_owner")
    user.request("POST", task_path + "/decisions", CANCEL | {"action": "cancel"}, status=409, error="decision_not_allowed")
    other.request("POST", run_path + "/repeat", REPEAT | {"expected_version": 1}, status=409, error="decision_not_allowed")
    assert db.execute("SELECT count(*) FROM qa.events").fetchone() == (4,)
    user.request("POST", run_path + "/cancel", CANCEL)
    assert other.request("GET", "/api/overview")["queue"] == []
    db.execute("DELETE FROM qa.saved_scenarios")
    repeated = other.request("POST", run_path + "/repeat", REPEAT, status=201)
    assert repeated["initiator"]["id"] == other.me["id"] and repeated["target"]["commit_sha"] == DEMO_SHA
    assert repeated["source_run_id"] == run["id"]
    for field in ("task_id", "test_id", "test_sha", "file_sha256", "plan_version", "image", "playwright", "chromium"):
        assert repeated[field] == run[field]
    cancel_url = "/api/runs/" + repeated["id"] + "/cancel"
    user.request("POST", cancel_url, CANCEL | {"idempotency_key": "not-initiator"}, status=403, error="forbidden_not_initiator")
    assert other.request("POST", cancel_url, CANCEL)["version"] == 3
    assert other.request("POST", run_path + "/repeat", REPEAT, status=201) == repeated
    assert other.request("GET", task_path) == task
    history = user.request("GET", "/api/runs")
    assert [r["id"] for r in history] == [repeated["id"], run["id"]]
    assert user.request("GET", f"/api/runs?task_id={task['id']}&commit_sha={DEMO_SHA}") == history[:1]
    assert user.request("GET", f"/api/runs?task_id=tsk_other&commit_sha={STAGE_SHA}") == []
    assert user.request("GET", "/api/runs?commit_sha=" + STAGE_SHA) == history[1:]
    assert history[0]["status"] == history[1]["status"] == "cancelled"


def test_saved_comparison_uses_pinned_repeat(user, clients, db, monkeypatch):
    left = user.create(environment="prod", version_no=1)["first_run_id"]
    other = clients().login()

    def finish(run_id):
        db.execute("""
            UPDATE qa.runs SET status = 'finished', conclusion = 'pass', version = 3,
                               started_at = now(), finished_at = now() WHERE id = %s
        """, (run_id,))

    def comparison():
        return other.request("GET", "/api/overview")["comparison"]

    finish(left)
    right = other.request("POST", f"/api/runs/{left}/repeat",
                          REPEAT | {"environment": "stage", "version_no": 2}, status=201)["id"]
    monkeypatch.setenv("QA_COMPARISON_RUN_ID", right)
    assert comparison() is None
    finish(right)
    pair = {"left_run_id": left, "right_run_id": right}
    assert comparison() == pair
    newer = user.request("POST", f"/api/runs/{right}/repeat", REPEAT, status=201)["id"]
    finish(newer)
    assert user.request("GET", "/api/overview")["comparison"] == pair
    monkeypatch.setenv("QA_COMPARISON_RUN_ID", newer)
    assert comparison() == {"left_run_id": right, "right_run_id": newer}
    same = user.request("POST", f"/api/runs/{newer}/repeat",
                        REPEAT | {"idempotency_key": "repeat-same"}, status=201)["id"]
    finish(same)
    for invalid in (same, left, "run_missing", ""):
        monkeypatch.setenv("QA_COMPARISON_RUN_ID", invalid)
        assert comparison() is None
    monkeypatch.delenv("QA_COMPARISON_RUN_ID")
    assert comparison() is None


def test_prod_rename_keeps_previous_runs(user, db):
    task = user.create(environment="prod", version_no=1)
    run_path = f"/api/runs/{task['first_run_id']}"
    db.execute("""
        UPDATE qa.runs SET status = 'finished', conclusion = 'pass', version = 3,
                           started_at = now(), finished_at = now() WHERE id = %s
    """, (task["first_run_id"],))
    db.execute("INSERT INTO qa.attempt_users VALUES (gen_random_uuid(), 'att_old', 'prod', now(), now())")
    db.execute("""
        INSERT INTO qa.researches (id, task_id, plan_version, environment, target, status, outcome, finished_at, lease_until)
        SELECT 'rsh_' || repeat('a', 24), id, plan_version, 'prod', target, 'finished', 'done', now(), NULL
        FROM qa.tasks WHERE id = %s
    """, (task["id"],))

    def stored():
        return [db.execute(query).fetchall() for query in (
            "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE connamespace = 'qa'::regnamespace ORDER BY 1, 2",
            "SELECT * FROM qa.measurements ORDER BY environment DESC", "SELECT * FROM qa.attempt_users",
            "SELECT * FROM qa.researches", "SELECT id, target FROM qa.tasks", "SELECT task_id, target FROM qa.plans",
            "SELECT id, target FROM qa.runs",
        )]

    paths = [run_path, run_path + "/report", f"/api/tasks/{task['id']}", f"/api/tasks/{task['id']}/plans"]
    before, shown = stored(), [user.request("GET", path) for path in paths]
    migration = (registry.ROOT / "apps/qa/api/migrations/0014_prod_rename.sql").read_text(encoding="utf-8")
    db.execute(migration.replace("demo-a", "previous").replace("prod", "demo-a").replace("previous", "prod"))
    db.execute("DELETE FROM qa.migrations WHERE name = '0014_prod_rename'")
    for rows in stored():
        assert "demo-a" in str(rows) and "'prod'" not in str(rows)

    registry.docker("exec", registry.STAND["id"], "psql", "-X", "-q", "-U", "postgres", "-d", "vibe", "-f", "/prepare-qa.sql")
    assert stored() == before
    assert [user.request("GET", path) for path in paths] == shown
    assert shown[0]["target"]["environment"] == "prod"
    assert user.create(environment="prod", version_no=1)["target"]["environment"] == "prod"


def test_concurrent_cancel_and_active_cancel(user, db):
    run_id = user.create()["first_run_id"]
    path = f"/api/runs/{run_id}/cancel"

    def cancel(i):
        with user.connect("POST", path, CANCEL | {"idempotency_key": f"cancel-key-{i}"}) as response:
            return response.status, json.loads(response.read())

    winner, loser = sorted(concurrent(cancel))
    assert winner[0] == 200 and loser[0] == 409 and loser[1]["code"] == "version_mismatch"
    assert db.execute("SELECT count(*) FROM qa.cancellations").fetchone() == (1,)
    active = user.create()["first_run_id"]
    db.execute("UPDATE qa.runs SET status = 'running', version = 2 WHERE id = %s", (active,))
    path = f"/api/runs/{active}/cancel"
    pending = user.request("POST", path, CANCEL | {"expected_version": 2})
    assert pending["status"] == "running" and pending["version"] == 3 and pending["cancel"]
    user.request("POST", path, {"idempotency_key": "cancel-again", "expected_version": 3},
                 status=409, error="decision_not_allowed")
    db.execute("UPDATE qa.runs SET status = 'cancelled', version = 4 WHERE id = %s", (active,))
    assert user.request("POST", path, CANCEL | {"expected_version": 2}) == pending


def test_retry_after_internal_error(user, db, monkeypatch):
    async def fail(*args):
        raise RuntimeError("Ошибка при записи действия.")

    with monkeypatch.context() as patch:
        patch.setattr(actions, "log_action", fail)
        error = user.request("POST", "/api/tasks", CREATE, status=500, error="internal_error")
        assert error["retryable"]
    assert db.execute("SELECT count(*) FROM qa.accepted_actions").fetchone() == (0,)
    task = user.request("POST", "/api/tasks", CREATE, status=201)
    assert user.request("POST", "/api/tasks", CREATE, status=201) == task
    assert user.request("GET", "/api/tasks") == [task]
    assert db.execute("SELECT count(*) FROM qa.events").fetchone() == (4,)


def test_event_failure_rolls_back_every_write(user, db):
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtext('qa.events'))")
        user.request("POST", "/api/tasks", CREATE, status=503, error="access_unavailable")
    for table in ("tasks", "plans", "tests", "runs", "accepted_actions", "events"):
        assert db.execute(f"SELECT count(*) FROM qa.{table}").fetchone() == (0,)
    user.request("POST", "/api/tasks", CREATE, status=201)
    assert db.execute("SELECT min(event_id), max(event_id) FROM qa.events").fetchone() == (1, 4)


def test_initiator_snapshot_after_resume(user, clients, db):
    task = user.create()
    run = "/api/runs/" + task["first_run_id"]
    user.request("POST", run + "/cancel", CANCEL)
    db.execute("UPDATE access.accounts SET display_name = 'Новое имя' WHERE login = %s", (user.credentials["login"],))
    user.login()
    assert user.me["display_name"] == "Новое имя"
    assert user.request("GET", "/api/tasks/" + task["id"]) == task
    assert user.request("GET", run)["initiator"] == task["author"]
    other = clients()
    registry.set_state(other.credentials["login"], "suspend")
    registry.set_state(other.credentials["login"], "resume")
    repeated = other.login().request("POST", run + "/repeat", REPEAT, status=201)
    assert db.execute("SELECT suspension_seq FROM qa.tasks").fetchone() == (0,)
    assert db.execute("SELECT suspension_seq FROM qa.runs WHERE id = %s", (task["first_run_id"],)).fetchone() == (0,)
    assert db.execute("SELECT suspension_seq FROM qa.runs WHERE id = %s", (repeated["id"],)).fetchone() == (1,)


def test_task_cancellation_before_first_run(user, clients, db):
    task = user.create()
    db.execute("""
        INSERT INTO qa.tasks (id, author_id, author_name, suspension_seq, kind, text, target, mode, status)
        SELECT 'tsk_plan', author_id, author_name, suspension_seq, 'text', 'Проверка', target, 'mock', 'awaiting_approval'
        FROM qa.tasks WHERE id = %s
    """, (task["id"],))
    db.execute("""
        INSERT INTO qa.plans (task_id, version, status, target, test_sha, rules_sha, diff_known, criteria, checks, data)
        SELECT 'tsk_plan', 1, 'proposed', target, test_sha, rules_sha, diff_known, criteria, checks, data
        FROM qa.plans WHERE task_id = %s
    """, (task["id"],))
    db.execute("UPDATE qa.tasks SET plan_version = 1 WHERE id = 'tsk_plan'")
    path = "/api/tasks/tsk_plan/decisions"
    body = CANCEL | {"action": "cancel"}
    clients().login().request("POST", path, body, status=403, error="forbidden_not_owner")
    result = user.request("POST", path, body)
    assert result["status"] == "cancelled" and result["version"] == 3 and result["first_run_id"] is None
    assert result["cancel"]["actor"] == task["author"]
    assert user.request("POST", path, body) == result
    assert user.request("GET", "/api/tasks/tsk_plan/plans")[0]["status"] == "superseded"
    assert db.execute("SELECT type FROM qa.events WHERE task_id='tsk_plan' ORDER BY seq").fetchall() == [
        ("cancel_requested",), ("plan_changed",), ("task_changed",),
    ]


def test_environment_and_catalog(user, db):
    def environments():
        overview = user.request("GET", "/api/overview")
        assert overview["runner"] == "offline"
        return {env["environment"]: env["status"] for env in overview["environments"]}

    assert environments() == {"stage": "ready", "prod": "ready"}
    db.execute("DELETE FROM environments.versions WHERE environment = 'prod'")
    db.execute("DELETE FROM qa.measurements WHERE environment = 'stage'")
    assert environments() == {"stage": "unavailable", "prod": "unregistered"}
    user.request("POST", "/api/tasks", CREATE, status=409, error="environment_unavailable")
    db.execute("INSERT INTO qa.measurements VALUES ('stage', 2, %s, 'instance-3', now())", (DEMO_SHA,))
    assert environments()["stage"] == "mismatch"
    user.request("POST", "/api/tasks", CREATE, status=409, error="environment_unavailable")
    db.execute("UPDATE qa.measurements SET commit_sha = %s WHERE environment = 'stage'", (STAGE_SHA,))
    for changes in ({"version_no": 1}, {"test_sha": DEMO_SHA}, {"scenario_ids": ["missing"]}):
        user.request("POST", "/api/tasks", CREATE | changes, status=409, error="version_mismatch")
    assert user.request("GET", "/api/tasks") == []
    user.request("POST", "/api/tasks", CREATE, status=201)
    registry.register("registry_admin", "stage", "https://stage.test", STAGE_SHA)
    assert environments()["stage"] == "unavailable"


@pytest.mark.parametrize("requested,stored", [
    (["login"], ["login"]),
    (["login", "smoke"], ["login"]),
    (["model-catalog", "login"], ["login", "model-catalog"]),
    (["smoke", "model-catalog", "auth-session", "login"], ["auth-session", "login", "model-catalog"]),
])
def test_scenario_set_creates_one_run(user, db, requested, stored):
    for scenario in ("auth-session", "login", "model-catalog"):
        add_scenario(db, scenario)
        db.execute("""
            UPDATE qa.saved_scenarios SET criteria = jsonb_set(criteria, '{0,id}', to_jsonb(scenario_id)),
                                          file_sha256 = encode(sha256(scenario_id::bytea), 'hex')
            WHERE scenario_id = %s
        """, (scenario,))
    task = user.create(scenario_ids=requested)
    assert task["scenario_ids"] == stored
    path = "/api/tasks/" + task["id"]
    assert user.request("GET", path) == task and user.request("GET", "/api/tasks") == [task]
    plan, = user.request("GET", path + "/plans")
    assert sorted(item["scenario_id"] for item in plan["checks"]) == sorted(["smoke", *stored])
    assert {item["selection"] for item in plan["checks"]} == {"required"}
    assert sorted(plan["blocks_if_missing"]) == sorted(["smoke", *stored])
    assert [item["id"] for item in plan["criteria"]] == stored
    tests = user.request("GET", path + "/tests")
    assert sorted(item["scenario_id"] for item in tests) == stored
    files = dict(db.execute("SELECT scenario_id, file_sha256 FROM qa.saved_scenarios").fetchall())
    assert all(item["status"] == "verified" and item["file_sha256"] == files[item["scenario_id"]] for item in tests)
    run, = user.request("GET", "/api/runs")
    first = next(item for item in tests if item["scenario_id"] == stored[0])
    assert run["id"] == task["first_run_id"] and run["test_id"] == task["test_id"] == first["id"]
    assert db.execute("SELECT type FROM qa.events ORDER BY event_id").fetchall() == [
        ("task_created",), ("plan_changed",), *[("test_changed",)] * len(stored), ("run_created",),
    ]
    user.request("POST", f"/api/runs/{run['id']}/cancel", CANCEL)
    repeated = user.request("POST", f"/api/runs/{run['id']}/repeat", REPEAT, status=201)
    assert repeated["task_id"] == task["id"] and repeated["plan_version"] == run["plan_version"]


def test_scenario_set_is_rejected_as_a_whole(user, db):
    for scenario in ("chat-reply", "login", "model-catalog"):
        add_scenario(db, scenario)
    scenario_ids = {"scenario_ids": ["smoke", "login", "model-catalog"]}
    db.execute("UPDATE qa.saved_scenarios SET test_sha = %s WHERE scenario_id = 'model-catalog'", (DEMO_SHA,))
    for changes in (scenario_ids, {"scenario_ids": ["login", "missing"]}):
        user.request("POST", "/api/tasks", CREATE | changes, status=409, error="version_mismatch")
    db.execute("UPDATE qa.saved_scenarios SET test_sha = %s", (TEST_SHA,))
    user.request("POST", "/api/tasks", CREATE | scenario_ids | {"version_no": 1}, status=409, error="version_mismatch")
    user.request("POST", "/api/tasks", CREATE | {"scenario_ids": ["chat-reply", "login"]},
                 status=422, error="validation_error")
    db.execute("DELETE FROM qa.measurements WHERE environment = 'stage'")
    user.request("POST", "/api/tasks", CREATE | scenario_ids, status=409, error="environment_unavailable")
    for table in ("tasks", "plans", "tests", "runs", "accepted_actions", "events"):
        assert db.execute(f"SELECT count(*) FROM qa.{table}").fetchone() == (0,)


def test_chat_reply_quota_and_stop(user, db):
    add_scenario(db, "chat-reply")
    body = CREATE | {"scenario_ids": ["chat-reply"]}
    db.execute("UPDATE access.settings SET paid_allowed = false")
    user.request("POST", "/api/tasks", body, status=503, error="paid_operations_stopped")
    user.create()
    db.execute("UPDATE access.settings SET paid_allowed = true")
    task = user.request("POST", "/api/tasks", body, status=201)
    path = "/api/runs/" + task["first_run_id"]
    user.request("POST", path + "/cancel", CANCEL)
    for scenario_ids in (["chat-reply"], ["chat-reply"], ["smoke", "chat-reply"]):
        user.create(scenario_ids=scenario_ids)

    def repeat(index):
        with user.connect("POST", path + "/repeat", REPEAT | {"idempotency_key": f"repeat-{index}"}) as response:
            if response.status == 429:
                assert 0 < int(response.getheader("Retry-After")) <= 86400
                assert json.loads(response.read())["code"] == "quota_exceeded"
            return response.status

    assert sorted(concurrent(repeat)) == [201, 429]
    assert user.request("POST", "/api/tasks", body, status=201) == task


def test_request_shape(user):
    path = "/api/tasks"
    for changes in (
        {"version_no": True}, {"version_no": 2.0}, {"version_no": "2"}, {"kind": "other"},
        {"environment": "local"}, {"scenario_ids": ["../path"]}, {"idempotency_key": " " * 8},
        {"scenario_ids": []}, {"scenario_ids": "smoke"}, {"scenario_ids": None}, {"scenario_id": "smoke"},
        {"scenario_ids": ["login", "login"]}, {"scenario_ids": ["chat-reply", "login"]},
        {"idempotency_key": "short"}, {"test_sha": "A" * 40}, {"url": "https://stage.test"},
        {"text": "лишнее"}, {"command": "run"}, {"path": "tests/file.ts"}, {"actor": {}},
    ):
        user.request("POST", path, CREATE | changes, status=422, error="validation_error")
    duplicate = json.dumps(CREATE).replace("{", '{"kind":"saved",').encode()
    for body in (duplicate, b"{", b"[]", b"null", b"\xff"):
        user.request("POST", path, body, status=422, error="validation_error")
    for value in ("\0", " ", "я" * 4001, None):
        user.request("POST", path, {
            "kind": "text", "environment": "stage", "version_no": 2,
            "text": value, "idempotency_key": secrets.token_hex(8),
        }, status=422, error="validation_error")
    for url in ("/api/runs?task_id=bad", "/api/runs?commit_sha=bad", "/api/tasks?after=1",
                "/api/tasks/1", "/api/events?after=1&after=2"):
        user.request("GET", url, status=422, error="validation_error")
    user.request("GET", "/api/tasks", {}, status=422, error="validation_error")
    user.request("DELETE", "/api/session", {}, status=422, error="validation_error")
    for changes in ({"expected_version": False}, {"action": "invalid"}, {"action": "cancel", "text": "лишнее"}):
        user.request("POST", "/api/tasks/tsk_missing/decisions", CANCEL | {"action": "cancel"} | changes,
                     status=422, error="validation_error")
    assert user.request("GET", "/api/tasks") == []


def test_future_operations(user):
    task = user.create()
    run = "/api/runs/" + task["first_run_id"]
    path = "/api/tasks/" + task["id"]
    for decision in (
        {"action": "retry"}, {"action": "approve", "plan_version": 1},
        {"action": "answer", "text": "Ответ"}, {"action": "revise", "plan_version": 1, "text": "Правка"},
    ):
        user.request("POST", path + "/decisions", CANCEL | decision, status=409, error="decision_not_allowed")
    user.request("GET", "/api/tests/" + task["test_id"] + "/file", status=403, error="file_withheld")
    user.request("GET", run + "/files/fil_1", status=404, error="not_found")
    user.request("GET", run + "/publication-preview", status=409, error="decision_not_allowed")
    assert user.request("GET", path + "/publications") == []
    user.request("POST", run + "/publications", CANCEL | {
        "base_sha": TEST_SHA, "file_sha256": FILE_SHA, "diff_sha256": FILE_SHA,
    }, status=409, error="decision_not_allowed")
    user.request("GET", "/api/publications/pub_1", status=404, error="not_found")
    user.request("POST", "/api/publications/pub_1/retry", CANCEL, status=404, error="not_found")
