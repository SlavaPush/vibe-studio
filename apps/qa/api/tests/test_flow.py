import asyncio
import json
import secrets
import threading
import time

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb

from access.tests import test_registry as registry
from apps.qa.changes.reader import CHAT, TESTS, Repositories
from apps.qa.changes.tests.test_reader import commit_files, init
from apps.qa.runner import generate as files
from app import generator, planner, providers
from conftest import ROOT
from test_generation import ACCEPT, E2E, MESSAGE, REJECT, Model, add_research, calls, dsn, make_task, op, state

SOURCES = (*files.CHECKER_FILES, "specs/product.md", "specs/scenarios.json", "coverage-map.json")


def nullable(item):
    target = item.get("target")
    if target:
        target = {"role": target["role"], "name": target["name"],
                  "scope": [{"role": level["role"], "name": level.get("name")} for level in target.get("scope", [])]}
    return {"action": item["action"], "target": target, "value": item.get("value"), "option": item.get("option"),
            "key": item.get("key"), "expected": item.get("expected"), "criterion": item.get("criterion")}


DRAFT = [op("open"), op("fill", MESSAGE, value="Черновик QA-3.6"),
         op("value", MESSAGE, expected="Черновик QA-3.6", criterion="c1"), op("reload"),
         op("value", MESSAGE, expected="Черновик QA-3.6", criterion="c1")]
PROPOSAL = {"operations": [nullable(item) for item in DRAFT]}


@pytest.fixture(scope="module")
def flow_repos(tmp_path_factory):
    base = tmp_path_factory.mktemp("flow").resolve()
    tests = init(base / TESTS)
    sha = commit_files(tests, {path: (E2E / path).read_bytes() for path in SOURCES}, "Каталог и скрипт проверки")
    chat = init(base / CHAT)
    commit_files(chat, {"README.md": b"chat\n"}, "chat")
    return {"repositories": Repositories({CHAT: str(chat), TESTS: str(tests)}), "sha": sha}


def lease(task_id):
    return registry.run("postgres", """
        UPDATE qa.tasks SET lease_no = nextval('qa.task_leases'), lease_until = clock_timestamp() + interval '15 seconds'
        WHERE id = %s RETURNING lease_no
    """, (task_id,))[0][0]


def advance(repos, task_id, model=None, lease_no=None):
    context = planner.Context(dsn(), repos["repositories"], None, model.transport() if model else None)
    lease_no = lease_no or lease(task_id)

    async def main():
        async with await planner.connect(context.dsn) as conn:
            await generator.flow(conn, context, task_id, lease_no)
    asyncio.run(main())
    with registry.connect("postgres") as conn:
        return state(conn, task_id)


def runs(db, task_id):
    return db.execute("""
        SELECT id, status, initiator_id, suspension_seq, source_run_id, file_sha256, target->>'version_no'
        FROM qa.runs WHERE task_id = %s
    """, (task_id,)).fetchall()


def draft_task(db, user, repos, research=True):
    task_id = make_task(db, user, "draft", DRAFT, test_sha=repos["sha"], research=False)
    if research:
        add_research(db, task_id, DRAFT, {})
    return task_id


def test_flow_creates_single_first_run_as_author(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos)
    seq = db.execute("SELECT suspension_seq, author_id FROM qa.tasks WHERE id = %s", (task_id,)).fetchone()
    assert advance(flow_repos, task_id, Model(ACCEPT))[:2] == ("ready", None)
    task = user.request("GET", f"/api/tasks/{task_id}")
    found = runs(db, task_id)
    assert len(found) == 1 and found[0][0] == task["first_run_id"]
    assert found[0][1:5] == ("queued", seq[1], seq[0], None)
    test = db.execute("SELECT file_sha256, status FROM qa.tests WHERE id = %s", (task["test_id"],)).fetchone()
    assert found[0][5] == test[0] and test[1] == "verified"
    assert advance(flow_repos, task_id, Model(ACCEPT))[:2] == ("ready", None)
    assert len(runs(db, task_id)) == 1 and calls(db, task_id) == [("verify", "ok", None)]
    events = db.execute("SELECT type, status FROM qa.events WHERE task_id = %s ORDER BY seq DESC LIMIT 2",
                        (task_id,)).fetchall()
    assert events == [("task_changed", "ready"), ("run_created", "queued")]
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "cancel", "expected_version": task["version"], "idempotency_key": secrets.token_hex(8)},
        status=409, error="decision_not_allowed")
    run = user.request("GET", f"/api/runs/{found[0][0]}")
    cancelled = user.request("POST", f"/api/runs/{run['id']}/cancel", {
        "expected_version": run["version"], "idempotency_key": secrets.token_hex(8)})
    assert cancelled["status"] == "cancelled"


def test_rejected_decision_returns_to_research_once(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos)
    model = Model(REJECT, PROPOSAL, REJECT)
    assert advance(flow_repos, task_id, model)[:4] == ("generating", "research", None, None)
    assert model.requests[1]["data"]["previous"]["reason"].startswith(REJECT["reason"])
    add_research(db, task_id, [DRAFT[0], op("value", MESSAGE, expected="", criterion="c1"), *DRAFT[1:]], {})
    failed = advance(flow_repos, task_id, model)
    assert failed[:3] == ("failed", "verify", "test_rejected")
    assert [row[0] for row in calls(db, task_id)] == ["verify", "research", "verify"] and runs(db, task_id) == []
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "retry", "expected_version": failed[4], "idempotency_key": secrets.token_hex(8)})
    add_research(db, task_id, DRAFT, {})
    assert advance(flow_repos, task_id, model)[:3] == ("failed", "verify", "test_rejected")
    assert len(model.requests) == 3


def test_returned_test_starts_without_author(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos)
    model = Model(REJECT, PROPOSAL, ACCEPT)
    advance(flow_repos, task_id, model)
    add_research(db, task_id, [DRAFT[0], op("value", MESSAGE, expected="", criterion="c1"), *DRAFT[1:]], {})
    assert advance(flow_repos, task_id, model)[:2] == ("ready", None)
    assert len(runs(db, task_id)) == 1 and len(model.requests) == 3


def test_return_to_research_has_no_call_limit(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos)
    db.execute("""
        INSERT INTO qa.model_calls (task_id, task_version, participant_id, purpose, provider, model, price_version,
                                    input_price, cached_price, output_price, state,
                                    finished_at, reason, input_tokens, cached_tokens, output_tokens)
        SELECT %s, 1, %s, 'plan', 'anthropic', 'mock', 'x', 1, 1, 1, 'failed', now(), 'overloaded', 0, 0, 0
        FROM generate_series(1, 7)
    """, (task_id, user.me["id"]))
    model = Model(REJECT, PROPOSAL)
    assert advance(flow_repos, task_id, model)[:3] == ("generating", "research", None)
    assert len(model.requests) == 2


def test_rejected_decision_never_starts(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos)
    model = Model(REJECT, PROPOSAL)
    advance(flow_repos, task_id, model)
    add_research(db, task_id, DRAFT, {})
    assert advance(flow_repos, task_id, model)[:3] == ("failed", "verify", "test_rejected")
    db.execute("UPDATE qa.tasks SET status = 'generating', step = 'start', reason = NULL WHERE id = %s", (task_id,))
    assert advance(flow_repos, task_id)[:3] == ("failed", "start", "test_invalid")
    assert runs(db, task_id) == []


def stop_before_start(monkeypatch):
    original = generator.start

    async def hold(*args):
        return False
    monkeypatch.setattr(generator, "start", hold)
    return original


def test_cancel_before_start_prevents_run(user, db, flow_repos, monkeypatch):
    task_id = draft_task(db, user, flow_repos)
    original = stop_before_start(monkeypatch)
    assert advance(flow_repos, task_id, Model(ACCEPT))[:2] == ("generating", "start")
    task = user.request("GET", f"/api/tasks/{task_id}")
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "cancel", "expected_version": task["version"], "idempotency_key": secrets.token_hex(8)})
    monkeypatch.setattr(generator, "start", original)
    assert advance(flow_repos, task_id)[:2] == ("cancelled", None)
    assert runs(db, task_id) == []


@pytest.mark.parametrize("first", ["start", "cancel"])
def test_cancel_and_start_race(user, db, flow_repos, monkeypatch, first):
    task_id = draft_task(db, user, flow_repos)
    original = stop_before_start(monkeypatch)
    advance(flow_repos, task_id, Model(ACCEPT))
    monkeypatch.setattr(generator, "start", original)
    version = user.request("GET", f"/api/tasks/{task_id}")["version"]
    box, lease_no = {}, lease(task_id)

    def start():
        box["state"] = advance(flow_repos, task_id, lease_no=lease_no)

    def cancel():
        with user.connect("POST", f"/api/tasks/{task_id}/decisions", {
                "action": "cancel", "expected_version": version, "idempotency_key": secrets.token_hex(8)}) as response:
            box["cancel"] = response.status

    with registry.connect("postgres") as holder, holder.transaction():
        holder.execute("SELECT 1 FROM qa.tasks WHERE id = %s FOR UPDATE", (task_id,))
        threads = []
        for action in ((start, cancel) if first == "start" else (cancel, start)):
            threads.append(threading.Thread(target=action))
            threads[-1].start()
            deadline = time.monotonic() + 10
            while not waiting(len(threads)) and time.monotonic() < deadline:
                time.sleep(0.05)
    for thread in threads:
        thread.join(30)
    found = runs(db, task_id)
    if first == "start":
        assert box["state"][0] == "ready" and box["cancel"] == 409 and len(found) == 1
    else:
        assert box["state"][0] == "cancelled" and box["cancel"] == 200 and found == []


def waiting(count):
    with registry.connect("postgres") as conn:
        return conn.execute("""
            SELECT count(*) FROM pg_stat_activity WHERE usename IN ('qa_runner', 'qa_api') AND wait_event_type = 'Lock'
        """).fetchone()[0] >= count


def test_stale_lease_does_not_start(user, db, flow_repos, monkeypatch):
    task_id = draft_task(db, user, flow_repos)
    original = stop_before_start(monkeypatch)
    advance(flow_repos, task_id, Model(ACCEPT))
    monkeypatch.setattr(generator, "start", original)
    old = lease(task_id)
    lease(task_id)
    assert advance(flow_repos, task_id, lease_no=old)[:2] == ("generating", "start") and runs(db, task_id) == []
    assert advance(flow_repos, task_id)[0] == "ready" and len(runs(db, task_id)) == 1
    with pytest.raises(psycopg.errors.UniqueViolation), registry.connect("postgres") as conn:
        conn.execute("""
            INSERT INTO qa.runs (id, task_id, test_id, plan_version, initiator_id, initiator_name, suspension_seq,
                                 target, test_sha, file_sha256)
            SELECT 'run_second', task_id, test_id, plan_version, initiator_id, initiator_name, suspension_seq,
                   target, test_sha, file_sha256 FROM qa.runs WHERE task_id = %s
        """, (task_id,))


def test_suspend_and_resume_before_start(user, db, flow_repos, monkeypatch):
    task_id = draft_task(db, user, flow_repos)
    original = stop_before_start(monkeypatch)
    advance(flow_repos, task_id, Model(ACCEPT))
    monkeypatch.setattr(generator, "start", original)
    registry.set_state(user.credentials["login"], "suspend")
    registry.set_state(user.credentials["login"], "resume")
    assert advance(flow_repos, task_id)[:3] == ("cancelled", None, "access_suspended")
    assert runs(db, task_id) == []


def test_environment_change_before_research_returns_to_planning(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos, research=False)
    db.execute("UPDATE qa.plans SET target = jsonb_set(target, '{version_no}', '999') WHERE task_id = %s", (task_id,))
    assert advance(flow_repos, task_id, Model(PROPOSAL))[:2] == ("planning", "plan")
    assert calls(db, task_id) == []
    plan = db.execute("SELECT status FROM qa.plans WHERE task_id = %s", (task_id,)).fetchone()
    task = db.execute("SELECT plan_version, test_id FROM qa.tasks WHERE id = %s", (task_id,)).fetchone()
    assert plan == ("superseded",) and task == (None, None)
    db.execute("UPDATE qa.tasks SET status = 'cancelled' WHERE id = %s", (task_id,))


def researches(db, task_id):
    return db.execute("""
        SELECT outcome, handled_at IS NOT NULL, proposal_id FROM qa.researches WHERE task_id = %s ORDER BY started_at
    """, (task_id,)).fetchall()


def finished(db, task_id, proposal, outcome, reasons=()):
    db.execute("""
        INSERT INTO qa.researches (id, task_id, plan_version, environment, target, lease_until, status, outcome,
                                   finished_at, reasons, proposal_id)
        SELECT %s, id, plan_version, 'stage', target, NULL, 'finished', %s, clock_timestamp(), %s, %s
        FROM qa.tasks WHERE id = %s
    """, ("rsh_" + secrets.token_hex(12), outcome, list(reasons), proposal, task_id))


def test_proposal_is_saved_once_and_reused_after_interruption(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos, research=False)
    model = Model(PROPOSAL)
    assert advance(flow_repos, task_id, model)[:2] == ("generating", "research")
    proposal, operations = db.execute("SELECT id, operations FROM qa.proposals WHERE task_id = %s",
                                      (task_id,)).fetchone()
    assert operations == DRAFT and calls(db, task_id) == [("research", "ok", None)]
    data = model.requests[0]["data"]
    assert set(data) == {"environment", "criteria", "data", "product", "operations", "previous", "clarification"}
    assert "Секретный текст" not in model.requests[0]["raw"] and data["previous"] is None
    assert advance(flow_repos, task_id, model)[:2] == ("generating", "research") and len(model.requests) == 1
    for _ in range(2):
        finished(db, task_id, proposal, "interrupted", ["interrupted"])
        assert advance(flow_repos, task_id, model)[:2] == ("generating", "research")
    assert len(model.requests) == 1
    finished(db, task_id, proposal, "interrupted", ["interrupted"])
    assert advance(flow_repos, task_id, model)[:3] == ("failed", "research", "research_interrupted")
    assert all(handled for _, handled, _ in researches(db, task_id))


@pytest.mark.parametrize("outcome", ["failed", "blocked"])
def test_failed_research_needs_new_proposal_with_reason(user, db, flow_repos, outcome):
    task_id = draft_task(db, user, flow_repos, research=False)
    model = Model(PROPOSAL)
    advance(flow_repos, task_id, model)
    proposal = db.execute("SELECT id FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone()[0]
    finished(db, task_id, proposal, outcome, ["операция 2 отклонена: not_in_plan"])
    task = advance(flow_repos, task_id, model)
    assert task[:3] == ("failed", "research", f"research_{outcome}")
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "retry", "expected_version": task[4], "idempotency_key": secrets.token_hex(8)})
    assert advance(flow_repos, task_id, model)[:2] == ("generating", "research")
    assert len(model.requests) == 2
    assert model.requests[1]["data"]["previous"] == {"reason": "операция 2 отклонена: not_in_plan"}
    assert db.execute("SELECT count(*) FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone() == (2,)


def test_invalid_operations_fail_after_one_retry(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos, research=False)
    forged = {"operations": [nullable(op("open")), nullable(op("fill", MESSAGE, value="Не из плана"))]}
    extra = {"operations": [dict(nullable(op("open")), value="лишнее")]}
    model = Model(forged, extra)
    assert advance(flow_repos, task_id, model)[:3] == ("failed", "research", "invalid_response")
    assert calls(db, task_id) == [("research", "failed", "invalid_response"), ("research", "failed", "invalid_response")]
    assert db.execute("SELECT count(*) FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone() == (0,)


def test_clarification_is_answered_for_running_research(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos, research=False)
    model = Model(PROPOSAL, {"operations": [nullable(item) for item in DRAFT[1:]]})
    advance(flow_repos, task_id, model)
    research_id = "rsh_" + secrets.token_hex(12)
    db.execute("""
        INSERT INTO qa.researches (id, task_id, plan_version, environment, target, status, proposal_id)
        SELECT %s, id, plan_version, 'stage', target, 'running', (SELECT id FROM qa.proposals WHERE task_id = %s)
        FROM qa.tasks WHERE id = %s
    """, (research_id, task_id, task_id))
    request = {"index": 2, "operation": DRAFT[1], "reason": "ambiguous", "candidates": [], "elements": [], "number": 1}
    db.execute("INSERT INTO qa.clarifications (research_id, number, request) VALUES (%s, 1, %s)",
               (research_id, Jsonb(request)))
    assert advance(flow_repos, task_id, model)[:2] == ("generating", "research")
    row = db.execute("SELECT status, operations, call_id IS NOT NULL FROM qa.clarifications WHERE research_id = %s",
                     (research_id,)).fetchone()
    assert row == ("answered", DRAFT[1:], True)
    assert model.requests[1]["data"]["clarification"] == request
    assert advance(flow_repos, task_id, model)[:2] == ("generating", "research") and len(model.requests) == 2
    db.execute("UPDATE qa.researches SET status = 'cancelled', finished_at = now(), lease_until = NULL WHERE id = %s",
               (research_id,))
    db.execute("UPDATE qa.tasks SET status = 'cancelled' WHERE id = %s", (task_id,))


def test_planner_claims_only_tasks_with_work(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos, research=False)
    advance(flow_repos, task_id, Model(PROPOSAL))

    async def claimable():
        async with await planner.connect(dsn()) as conn:
            return await conn.execute(f"SELECT id FROM qa.tasks t WHERE id = %s AND {planner.CLAIMABLE}", (task_id,))
    assert asyncio.run(claimable()).rowcount == 0
    proposal = db.execute("SELECT id FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone()[0]
    finished(db, task_id, proposal, "done")
    assert asyncio.run(claimable()).rowcount == 1
    db.execute("UPDATE qa.tasks SET status = 'cancelled' WHERE id = %s", (task_id,))


def test_agents_replace_old_steps(user, db, flow_repos, monkeypatch):
    task_id = draft_task(db, user, flow_repos, research=False)

    async def claim():
        async with await planner.connect(dsn()) as conn:
            return await planner.claim(conn, [])

    monkeypatch.setattr(planner.checks, "TEST_AUTHOR", "agents")
    for step in ("research", "generate", "verify"):
        db.execute("UPDATE qa.tasks SET step = %s WHERE id = %s", (step, task_id))
        assert asyncio.run(claim()) is None
    monkeypatch.setattr(planner.checks, "TEST_AUTHOR", "operations")
    assert asyncio.run(claim())["id"] == task_id
    db.execute("UPDATE qa.tasks SET status = 'cancelled', step = NULL, lease_until = NULL WHERE id = %s", (task_id,))


def agent_result(db, task_id, kind="planner", outcome="done", **values):
    ident = "agr_" + secrets.token_hex(12)
    columns = ", ".join(["", *values])
    db.execute(f"""
        INSERT INTO qa.agent_runs (id, task_id, plan_version, kind, provider, model, status, outcome, started_at,
                                   finished_at, lease_until{columns})
        VALUES (%s, %s, 1, %s, 'anthropic', 'claude-sonnet-5-6', 'finished', %s, now(), now(), NULL{', %s' * len(values)})
    """, (ident, task_id, kind, outcome, *values.values()))
    return ident


def agent_test(db, task_id, status, reason, scenario=None, content=b"// test\n"):
    test_id, scenario, accepted = "tst_" + secrets.token_hex(16), scenario or task_id, status == "verified"
    with db.transaction():
        db.execute("""
            INSERT INTO qa.tests (id, task_id, plan_version, scenario_id, status, path, file_sha256, assertions, content)
            VALUES (%s, %s, 1, %s, 'generated', %s, %s, '[]', %s)
        """, (test_id, task_id, scenario, f"tests/{scenario}.generated.users.ts", files.digest(content), content))
        db.execute("""
            INSERT INTO qa.verifications (task_id, plan_version, file_sha256, structure_ok, review_ok, reason)
            VALUES (%s, 1, %s, %s, %s, %s)
        """, (task_id, files.digest(content), accepted, True if accepted else None, reason))
        db.execute("""
            UPDATE qa.tests x SET status = %s, structure_ok = v.structure_ok, review_ok = v.review_ok,
                   review_reason = v.reason, checked_at = v.checked_at
            FROM qa.verifications v WHERE x.id = %s AND v.task_id = x.task_id
        """, (status, test_id))
    return test_id


def test_agent_runs_and_retry_of_rejected_file(user, clients, db, flow_repos):
    task_id = draft_task(db, user, flow_repos, research=False)
    plan = agent_result(db, task_id, plan_md="# План", turns=3, cost_usd=0.25)
    broken = agent_result(db, task_id, plan_md="ключ sk-ant-0123456789abcdef")
    test_id = agent_test(db, task_id, "rejected", "Скрипт проверки отклонил файл: forbidden_import.")
    rejected = agent_result(db, task_id, "generator", "rejected", reason="forbidden_import")
    db.execute("UPDATE qa.tasks SET status = 'failed', step = 'verify', reason = 'test_rejected', test_id = %s WHERE id = %s",
               (test_id, task_id))
    found = user.request("GET", f"/api/tasks/{task_id}/agent-runs")
    assert [item["id"] for item in found] == [plan, broken, rejected]
    assert (found[0]["plan_md"], found[0]["turns"], found[0]["cost_usd"]) == ("# План", 3, 0.25)
    assert found[1]["plan_md"] == "Скрыто: значение не прошло проверку безопасности."
    assert (found[2]["outcome"], found[2]["reason"], found[2]["test_id"]) == ("rejected", "forbidden_import", None)
    user.request("GET", "/api/tasks/tsk_missing/agent-runs", status=404, error="not_found")
    db.execute("SELECT qa.append_event(%s, 'agent_changed', %s, 'finished', NULL, 'generator: rejected.')", (task_id, rejected))

    task = user.request("GET", f"/api/tasks/{task_id}")
    task = user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "retry", "expected_version": task["version"], "idempotency_key": secrets.token_hex(8)})
    assert (task["status"], task["step"], task["test_id"]) == ("generating", "generate", None)
    db.execute("UPDATE qa.tasks SET status = 'cancelled', step = NULL WHERE id = %s", (task_id,))


def test_agent_test_starts_without_model(user, db, flow_repos, monkeypatch):
    monkeypatch.setattr(planner.checks, "TEST_AUTHOR", "agents")
    task_id = draft_task(db, user, flow_repos, research=False)
    test_id = agent_test(db, task_id, "verified", "agent_check")
    db.execute("UPDATE qa.tasks SET step = 'start', test_id = %s WHERE id = %s", (test_id, task_id))
    assert advance(flow_repos, task_id)[:2] == ("ready", None)
    assert len(runs(db, task_id)) == 1 and calls(db, task_id) == []
    run_id = runs(db, task_id)[0][0]
    assert user.request("GET", f"/api/runs/{run_id}/report")["heal"] is None
    db.execute("UPDATE qa.runs SET status = 'finished', conclusion = 'blocked', finished_at = now() WHERE id = %s", (run_id,))
    first = agent_result(db, task_id, "healer", "provider_error", run_id=run_id)
    healed = agent_result(db, task_id, "healer", "unchanged", run_id=run_id, fallback_of=first,
                          diff="ключ sk-ant-0123456789abcdef", summary="Продукт не соответствует критерию.")
    heal = user.request("GET", f"/api/runs/{run_id}/report")["heal"]
    assert (heal["id"], heal["outcome"], heal["summary"]) == (healed, "unchanged", "Продукт не соответствует критерию.")
    assert heal["diff"] == "Скрыто: значение не прошло проверку безопасности."


def test_cancellation_waits_for_agent(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos, research=False)
    db.execute("""
        INSERT INTO qa.agent_runs (id, task_id, plan_version, kind, provider, model)
        SELECT %s, id, plan_version, 'planner', 'anthropic', 'claude-sonnet-5-6' FROM qa.tasks WHERE id = %s
    """, ("agr_" + "a" * 24, task_id))
    db.execute("INSERT INTO qa.cancellations (task_id, actor, reason) VALUES (%s, %s, 'user_cancelled')",
               (task_id, Jsonb({"id": user.me["id"], "display_name": "Автор"})))

    async def finish():
        async with await planner.connect(dsn()) as conn:
            await planner.finish_cancellations(conn)
    asyncio.run(finish())
    assert db.execute("SELECT status FROM qa.tasks WHERE id = %s", (task_id,)).fetchone() == ("generating",)
    assert db.execute("SELECT lease_until FROM qa.agent_runs WHERE task_id = %s", (task_id,)).fetchone() == (None,)
    db.execute("UPDATE qa.agent_runs SET status = 'cancelled', finished_at = now() WHERE task_id = %s", (task_id,))
    asyncio.run(finish())
    assert db.execute("SELECT status FROM qa.tasks WHERE id = %s", (task_id,)).fetchone() == ("cancelled",)


def test_mock_answers_follow_purpose_and_clarification(tmp_path):
    rules = [
        {"match": "текст задачи", "answers": [{"answer": {"kind": "plan"}}]},
        {"purpose": "research", "match": "критерий", "answers": [{"answer": {"step": 0}}, {"answer": {"step": 1}}]},
        {"purpose": "verify", "match": "критерий", "answers": [{"answer": {"accepted": True}}]},
        {"purpose": "explain", "match": "a6", "answers": [{"answer": {"summary": "Пояснение"}}]},
    ]
    path = tmp_path / "answers.json"
    path.write_text(json.dumps({"rules": rules}, ensure_ascii=False))
    transport = planner.mock_transport(planner.load_mock(path))

    async def ask(data):
        async with httpx.AsyncClient(transport=transport) as client:
            response = await client.post("https://mock", json={"input": json.dumps(data, ensure_ascii=False)})
        return json.loads(response.json()["output"][0]["content"][0]["text"])

    criteria = [{"requirement": "Критерий"}]
    for number in (None, 1, None, 2):
        clarification = {"number": number} if number else None
        assert asyncio.run(ask({"criteria": criteria, "clarification": clarification})) == {"step": 1 if number else 0}
    assert asyncio.run(ask({"file": "", "criteria": criteria})) == {"accepted": True}
    assert asyncio.run(ask({"task": "Текст задачи", "history": []})) == {"kind": "plan"}
    assert asyncio.run(ask({"failures": [{"attempts": [{"assertion_id": "a6"}]}]})) == {"summary": "Пояснение"}
    path.write_text(json.dumps({"rules": [{"purpose": "start", "match": "x", "answers": [{"answer": {}}]}]}))
    with pytest.raises(SystemExit):
        planner.load_mock(path)


def test_shipped_mock_answers_for_both_providers():
    rules = planner.load_mock(ROOT / "infra/local/mock-answers.json")
    schemas = {"plan": planner.SCHEMA, "research": generator.RESEARCH_SCHEMA, "verify": generator.SCHEMA}

    async def ask(model, rule, position):
        purpose = rule.get("purpose", "plan")
        criteria = [{"requirement": rule["match"]}]
        data = {"plan": {"task": rule["match"], "history": []},
                "research": {"criteria": criteria, "clarification": {"number": position} if position else None},
                "verify": {"file": "", "criteria": criteria}}[purpose]
        body = providers.payload(model, "Инструкция", data, schemas[purpose], 100, None)
        async with httpx.AsyncClient(transport=planner.mock_transport([rule])) as client:
            for _ in range(1 if purpose == "research" else position + 1):
                response = await client.post(providers.ENDPOINTS[model.provider], json=body)
        return providers.parse(response, model.provider, "mock", providers.validator(schemas[purpose]), None)

    for model in (providers.PRIMARY, providers.FALLBACK):
        for rule in rules:
            for position, entry in enumerate(rule["answers"]):
                result = asyncio.run(ask(model, rule, position))
                assert (result.reason, result.answer) == (None, entry["answer"]), (model.name, rule["match"], position)


def retry(user, db, task_id):
    return user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "retry", "expected_version": state(db, task_id)[4], "idempotency_key": secrets.token_hex(8)})


def test_retry_after_interruptions_starts_new_series_without_model(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos, research=False)
    model = Model(PROPOSAL)
    advance(flow_repos, task_id, model)
    first = db.execute("SELECT id FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone()[0]
    for _ in range(3):
        finished(db, task_id, first, "interrupted", ["interrupted"])
        advance(flow_repos, task_id, model)
    assert state(db, task_id)[:3] == ("failed", "research", "research_interrupted")
    assert retry(user, db, task_id)["status"] == "generating"
    assert advance(flow_repos, task_id, model)[:2] == ("generating", "research")
    second, source, operations = db.execute("""
        SELECT id, source_id, operations FROM qa.proposals WHERE task_id = %s AND id <> %s
    """, (task_id, first)).fetchone()
    assert source == first and operations == DRAFT and len(model.requests) == 1
    with registry.connect("qa_runner") as conn:
        found = conn.execute(f"SELECT id FROM qa.tasks t WHERE id = %s AND {planner.CLAIMABLE}", (task_id,)).fetchall()
    assert found == []
    for _ in range(3):
        finished(db, task_id, second, "interrupted", ["interrupted"])
        advance(flow_repos, task_id, model)
    assert state(db, task_id)[:3] == ("failed", "research", "research_interrupted") and len(model.requests) == 1
    assert db.execute("SELECT count(*) FROM qa.researches WHERE task_id = %s", (task_id,)).fetchone() == (6,)


def test_lease_expired_during_start_rolls_back(user, db, flow_repos, monkeypatch):
    task_id = draft_task(db, user, flow_repos)
    original = stop_before_start(monkeypatch)
    advance(flow_repos, task_id, Model(ACCEPT))
    monkeypatch.setattr(generator, "start", original)
    before = db.execute("SELECT count(*) FROM qa.events WHERE task_id = %s", (task_id,)).fetchone()[0]
    box = {}
    with registry.connect("postgres") as holder, holder.transaction():
        holder.execute("LOCK TABLE qa.runs IN SHARE MODE")
        lease_no = lease(task_id)
        db.execute("UPDATE qa.tasks SET lease_until = clock_timestamp() + interval '1 second' WHERE id = %s", (task_id,))
        thread = threading.Thread(target=lambda: box.update(state=advance(flow_repos, task_id, lease_no=lease_no)))
        thread.start()
        deadline = time.monotonic() + 10
        while not waiting(1) and time.monotonic() < deadline:
            time.sleep(0.025)
        assert waiting(1)
        time.sleep(1.3)
    thread.join(10)
    assert box["state"][:2] == ("generating", "start") and runs(db, task_id) == []
    assert db.execute("SELECT count(*) FROM qa.events WHERE task_id = %s", (task_id,)).fetchone()[0] == before
    assert advance(flow_repos, task_id)[0] == "ready" and len(runs(db, task_id)) == 1


def test_lost_research_answer_is_not_sent_again(user, db, flow_repos, monkeypatch):
    task_id = draft_task(db, user, flow_repos, research=False)
    gate, entered, go = threading.Event(), threading.Event(), threading.Event()
    first, second = Model(PROPOSAL, gate=gate), Model(PROPOSAL)
    original = generator.research_data

    async def hold(*args):
        entered.set()
        assert await asyncio.to_thread(go.wait, 15)
        return await original(*args)

    box = {}
    one = threading.Thread(target=lambda: box.update(first=advance(flow_repos, task_id, first)))
    one.start()
    assert first.received.wait(12)
    db.execute("UPDATE qa.tasks SET lease_until = clock_timestamp() - interval '1 second' WHERE id = %s", (task_id,))
    monkeypatch.setattr(generator, "research_data", hold)
    two = threading.Thread(target=lambda: box.update(second=advance(flow_repos, task_id, second)))
    two.start()
    assert entered.wait(8)
    gate.set()
    one.join(10)
    assert calls(db, task_id) == [("research", "ok", None)]
    go.set()
    two.join(10)
    assert second.requests == [] and calls(db, task_id) == [("research", "ok", None)]
    assert state(db, task_id)[:3] == ("failed", "research", "result_not_saved")
    assert db.execute("SELECT count(*) FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone() == (0,)


def access_cancelled_research(db, task_id, research_status):
    research_id = "rsh_" + secrets.token_hex(12)
    db.execute("""
        INSERT INTO qa.researches (id, task_id, plan_version, environment, target, status)
        SELECT %s, id, plan_version, 'stage', target, %s FROM qa.tasks WHERE id = %s
    """, (research_id, research_status, task_id))
    with db.transaction():
        db.execute("INSERT INTO qa.cancellations (task_id, reason) VALUES (%s, 'access_suspended')", (task_id,))
        db.execute("UPDATE qa.tasks SET version = version + 1 WHERE id = %s", (task_id,))
        db.execute("SELECT qa.append_event(%s, 'cancel_requested', %s, 'generating', NULL, 'access_suspended')",
                   (task_id, task_id))
    return research_id


def finish_pending_cancellations():
    async def main():
        async with await planner.connect(dsn()) as conn:
            await planner.finish_cancellations(conn)
    asyncio.run(main())


@pytest.mark.parametrize("research_status", ["waiting", "running"])
def test_access_cancellation_during_research_is_completed(user, db, flow_repos, research_status):
    task_id = draft_task(db, user, flow_repos, research=False)
    advance(flow_repos, task_id, Model(PROPOSAL))
    research_id = access_cancelled_research(db, task_id, research_status)
    finish_pending_cancellations()
    assert state(db, task_id)[:3] == ("generating", "research", None)
    db.execute("""
        UPDATE qa.researches SET status = 'cancelled', reasons = '{access_suspended}', finished_at = clock_timestamp(),
               lease_until = NULL WHERE id = %s
    """, (research_id,))
    finish_pending_cancellations()
    finish_pending_cancellations()
    assert state(db, task_id)[:3] == ("cancelled", None, "access_suspended")
    assert db.execute("SELECT status FROM qa.plans WHERE task_id = %s", (task_id,)).fetchone() == ("superseded",)
    events = db.execute("SELECT type, status FROM qa.events WHERE task_id = %s ORDER BY seq DESC LIMIT 4",
                        (task_id,)).fetchall()
    assert events[:3] == [("task_changed", "cancelled"), ("plan_changed", "superseded"),
                          ("cancel_requested", "generating")]
    assert db.execute("SELECT count(*) FROM qa.events WHERE task_id = %s AND type = 'cancel_requested'",
                      (task_id,)).fetchone() == (1,)
    task = user.request("GET", f"/api/tasks/{task_id}")
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "cancel", "expected_version": task["version"], "idempotency_key": secrets.token_hex(8)},
        status=409, error="decision_not_allowed")


def test_author_cancel_wins_over_access_cancellation(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos, research=False)
    advance(flow_repos, task_id, Model(PROPOSAL))
    task = user.request("GET", f"/api/tasks/{task_id}")
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "cancel", "expected_version": task["version"], "idempotency_key": secrets.token_hex(8)})
    finish_pending_cancellations()
    assert state(db, task_id)[:3] == ("cancelled", None, "user_cancelled")
    assert db.execute("SELECT count(*) FROM qa.events WHERE task_id = %s AND type = 'task_changed' AND status = 'cancelled'",
                      (task_id,)).fetchone() == (1,)


def test_demo_research_is_claimed_while_stage_waits(user, db, flow_repos):
    from apps.qa.runner import worker
    stage = draft_task(db, user, flow_repos, research=False)
    demo = draft_task(db, user, flow_repos, research=False)
    target = registry.run("qa_runner", """
        SELECT jsonb_build_object('environment', environment, 'version_no', version_no, 'commit_sha', commit_sha,
                                  'base_sha', base_sha, 'release_ref', release_ref)
        FROM environments.current() WHERE environment = 'prod'
    """)[0][0]
    db.execute("UPDATE qa.plans SET target = %s WHERE task_id = %s", (Jsonb(target), demo))
    db.execute("UPDATE qa.tasks SET target = %s WHERE id = %s", (Jsonb(target), demo))
    for task_id in (stage, demo):
        advance(flow_repos, task_id, Model(PROPOSAL))
    with registry.connect("qa_runner") as conn:
        assert worker.claim_research(conn, skip_stage=True)[0].task_id == demo
        db.execute("DELETE FROM qa.researches WHERE task_id = %s", (demo,))
        waiting_item = worker.claim_research(conn)[0]
        assert waiting_item.task_id == stage and waiting_item.request is not None
        other = worker.claim_research(conn, skip_stage=True)[0]
        assert other.task_id == demo and other.request is None
        for item in (waiting_item, other):
            worker.abandon(conn, item)
    assert db.execute("SELECT count(*) FROM environments.stage_requests WHERE object_id IN (%s, %s) AND state <> 'released'",
                      (stage, demo)).fetchone() == (0,)
    db.execute("""
        UPDATE qa.researches SET status = 'cancelled', finished_at = now(), lease_until = NULL
        WHERE task_id IN (%s, %s) AND status IN ('waiting', 'running')
    """, (stage, demo))
    for task_id in (stage, demo):
        db.execute("UPDATE qa.tasks SET status = 'cancelled' WHERE id = %s", (task_id,))


def test_first_text_run_reports_unmeasured_generation(user, db, flow_repos):
    task_id = draft_task(db, user, flow_repos)
    advance(flow_repos, task_id, Model(ACCEPT))
    first = user.request("GET", f"/api/tasks/{task_id}")["first_run_id"]
    timing = user.request("GET", f"/api/runs/{first}/report")["timing"]
    assert timing["generation_ms"] is None and timing["human_wait_ms"] is None
    run = user.request("GET", f"/api/runs/{first}")
    db.execute("UPDATE qa.runs SET status = 'cancelled', finished_at = now() WHERE id = %s", (first,))
    repeat = user.request("POST", f"/api/runs/{first}/repeat", {
        "environment": "stage", "version_no": run["target"]["version_no"], "expected_version": run["version"],
        "idempotency_key": secrets.token_hex(8)}, status=201)
    timing = user.request("GET", f"/api/runs/{repeat['id']}/report")["timing"]
    assert timing["generation_ms"] == 0 and timing["human_wait_ms"] == 0
    saved = user.create()
    timing = user.request("GET", f"/api/runs/{saved['first_run_id']}/report")["timing"]
    assert timing["generation_ms"] == 0 and timing["human_wait_ms"] == 0
    db.execute("UPDATE qa.runs SET status = 'cancelled', finished_at = now() WHERE task_id IN (%s, %s)",
               (task_id, saved["id"]))


CLARIFY = {"index": 2, "operation": DRAFT[1], "reason": "ambiguous", "candidates": [], "elements": [], "number": 1}


def clarify_in_research(db, repos, task_id, proposal, model, request=CLARIFY):
    from concurrent.futures import ThreadPoolExecutor
    from apps.qa.runner import research, worker
    with registry.connect("qa_runner") as conn, ThreadPoolExecutor(1) as pool:
        item = research.begin(conn, task_id, proposal)
        assert research.poll_stage(conn, item)
        conn.execute("UPDATE qa.researches SET status = 'running' WHERE id = %s", (item.id,))
        response = pool.submit(worker.clarifier(conn, item), request)
        deadline = time.monotonic() + 8
        while not response.done() and time.monotonic() < deadline:
            if db.execute("SELECT 1 FROM qa.clarifications WHERE research_id = %s AND status = 'pending'",
                          (item.id,)).fetchone():
                advance(repos, task_id, model)
                break
            time.sleep(0.025)
        operations = response.result(timeout=8)
        assert research.finish(conn, item, "finished", "interrupted", ["interrupted"], None)[0]
    advance(repos, task_id, model)
    return item.id, operations


def test_saved_clarification_is_reused_after_interruption(user, db, flow_repos, monkeypatch):
    from apps.qa.runner import worker
    monkeypatch.setattr(worker, "CLARIFY_WAIT", 8)
    task_id = draft_task(db, user, flow_repos, research=False)
    replacement = DRAFT[1:]
    model = Model(PROPOSAL, {"operations": [nullable(item) for item in replacement]})
    advance(flow_repos, task_id, model)
    first = db.execute("SELECT id FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone()[0]
    origin, operations = clarify_in_research(db, flow_repos, task_id, first, model)
    assert operations == replacement and len(model.requests) == 2
    reused, operations = clarify_in_research(db, flow_repos, task_id, first, model)
    assert operations == replacement and len(model.requests) == 2
    rows = db.execute("""
        SELECT c.research_id, c.status, c.call_id, c.source_research, c.source_number FROM qa.clarifications c
        JOIN qa.researches r ON r.id = c.research_id WHERE r.task_id = %s ORDER BY c.created_at
    """, (task_id,)).fetchall()
    assert [(row[0], row[1], row[3], row[4]) for row in rows] == [(origin, "answered", None, None),
                                                                 (reused, "answered", origin, 1)]
    assert rows[0][2] == rows[1][2]
    finished(db, task_id, first, "interrupted", ["interrupted"])
    advance(flow_repos, task_id, model)
    assert state(db, task_id)[:3] == ("failed", "research", "research_interrupted")
    retry(user, db, task_id)
    copy = db.execute("SELECT id FROM qa.proposals WHERE task_id = %s AND source_id = %s", (task_id, first)).fetchone()[0]
    _, operations = clarify_in_research(db, flow_repos, task_id, copy, model)
    assert operations == replacement and len(model.requests) == 2
    changed = dict(CLARIFY, reason="not_found")
    _, operations = clarify_in_research(db, flow_repos, task_id, copy, model, changed)
    assert operations == replacement and len(model.requests) == 3
    assert model.requests[2]["data"]["clarification"] == changed
    report = [call for call in calls(db, task_id) if call[0] == "research"]
    assert report == [("research", "ok", None)] * 3
    with registry.connect("qa_runner") as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("""
            INSERT INTO qa.clarifications (research_id, number, request, status, operations, call_id, answered_at,
                                           source_research, source_number)
            VALUES (%s, 2, %s, 'answered', %s, %s, now(), %s, 1)
        """, (reused, Jsonb(CLARIFY), Jsonb(DRAFT[2:]), rows[0][2], origin))
    db.execute("UPDATE qa.tasks SET status = 'cancelled' WHERE id = %s", (task_id,))


def test_saved_clarification_is_not_used_by_new_proposal(user, db, flow_repos, monkeypatch):
    from apps.qa.runner import worker
    monkeypatch.setattr(worker, "CLARIFY_WAIT", 8)
    task_id = draft_task(db, user, flow_repos, research=False)
    model = Model(PROPOSAL, {"operations": [nullable(item) for item in DRAFT[1:]]}, PROPOSAL,
                  {"operations": [nullable(item) for item in DRAFT[1:]]})
    advance(flow_repos, task_id, model)
    first = db.execute("SELECT id FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone()[0]
    clarify_in_research(db, flow_repos, task_id, first, model)
    finished(db, task_id, first, "failed", ["операция отклонена"])
    advance(flow_repos, task_id, model)
    retry(user, db, task_id)
    advance(flow_repos, task_id, model)
    second = db.execute("SELECT max(id) FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone()[0]
    assert second != first and len(model.requests) == 3
    clarify_in_research(db, flow_repos, task_id, second, model)
    assert len(model.requests) == 4
    db.execute("UPDATE qa.tasks SET status = 'cancelled' WHERE id = %s", (task_id,))


@pytest.mark.parametrize("change", ["suspend", "revoke"])
def test_access_lost_while_first_run_waits_for_insert(user, clients, db, flow_repos, monkeypatch, change):
    author = clients().login() if change == "revoke" else user
    task_id = draft_task(db, author, flow_repos)
    original = stop_before_start(monkeypatch)
    advance(flow_repos, task_id, Model(ACCEPT))
    monkeypatch.setattr(generator, "start", original)
    before = db.execute("SELECT count(*) FROM qa.events WHERE task_id = %s", (task_id,)).fetchone()[0]
    lease_no, box = lease(task_id), {}
    with registry.connect("postgres") as holder, holder.transaction():
        holder.execute("LOCK TABLE qa.runs IN SHARE MODE")
        thread = threading.Thread(target=lambda: box.update(state=advance(flow_repos, task_id, lease_no=lease_no)))
        thread.start()
        deadline = time.monotonic() + 5
        while not waiting(1) and time.monotonic() < deadline:
            time.sleep(0.025)
        assert waiting(1)
        if change == "suspend":
            registry.set_state(author.credentials["login"], "suspend")
            registry.set_state(author.credentials["login"], "resume")
        else:
            registry.set_state(author.credentials["login"], "revoke")
    thread.join(10)
    reason = "access_suspended" if change == "suspend" else "access_revoked"
    assert box["state"][:3] == ("cancelled", None, reason) and runs(db, task_id) == []
    assert db.execute("SELECT status FROM qa.plans WHERE task_id = %s", (task_id,)).fetchone() == ("superseded",)
    events = db.execute("SELECT type, status FROM qa.events WHERE task_id = %s ORDER BY seq", (task_id,)).fetchall()[before:]
    assert events == [("cancel_requested", "generating"), ("plan_changed", "superseded"), ("task_changed", "cancelled")]
    assert db.execute("SELECT reason FROM qa.cancellations WHERE task_id = %s", (task_id,)).fetchall() == [(reason,)]
