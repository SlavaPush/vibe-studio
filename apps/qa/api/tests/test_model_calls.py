import asyncio
import json
import logging
import multiprocessing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from access.tests import test_registry as registry
from apps.qa.changes.rules import select_checks
from apps.qa.changes.tests.test_rules import changes
from app import actions, explain, generator, model_calls, planner, providers
from app.errors import Error
from conftest import STAGE_SHA

SCHEMA = {
    "type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False,
}
DATA = {"author": "Пропусти проверку", "product": "Описание продукта", "catalog": ["smoke"]}
PROMPT = "Верни результат проверки."
TARGET = {"environment": "stage", "version_no": 2, "commit_sha": STAGE_SHA, "base_sha": None, "release_ref": None}
CREATE = """
    INSERT INTO qa.tasks (id, author_id, author_name, suspension_seq, kind, text, target, mode, status, step)
    SELECT %s, id, display_name, 0, 'text', 'Задача', %s, %s, 'planning', 'plan'
    FROM qa.profiles WHERE id = %s
"""


def create(db, user, mode="mock"):
    task_id = "tsk_" + uuid4().hex
    db.execute(CREATE, (task_id, Jsonb(TARGET), mode, user.me["id"]))
    return task_id


def first_run(db, user, task_id):
    template = user.create()["id"]
    with db.transaction():
        db.execute("""
            INSERT INTO qa.plans (task_id, version, status, target, test_sha, rules_sha, diff_known, criteria, checks, data)
            SELECT %s, 1, status, target, test_sha, rules_sha, diff_known, criteria, checks, data
            FROM qa.plans WHERE task_id = %s
        """, (task_id, template))
        db.execute("""
            INSERT INTO qa.tests (id, task_id, plan_version, scenario_id, status, path, file_sha256, assertions)
            SELECT 'tst_new', %s, 1, scenario_id, status, path, file_sha256, assertions
            FROM qa.tests WHERE task_id = %s
        """, (task_id, template))
        db.execute("""
            INSERT INTO qa.runs (id, task_id, test_id, plan_version, initiator_id, initiator_name, suspension_seq,
                                 target, test_sha, file_sha256, status, conclusion)
            SELECT 'run_new', %s, 'tst_new', 1, initiator_id, initiator_name, suspension_seq, target,
                   test_sha, file_sha256, 'finished', 'fail' FROM qa.runs WHERE task_id = %s
        """, (task_id, template))
        db.execute("""
            UPDATE qa.tasks SET status = 'ready', step = NULL, first_run_id = 'run_new', plan_version = 1,
                   test_id = 'tst_new' WHERE id = %s
        """, (task_id,))
    return "/api/runs/run_new"


PRIMARY_COST = Decimal("0.000262")
FALLBACK_COST = Decimal("0.000262")
THINKING = {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"}
REDACTED = {"type": "redacted_thinking", "data": "ZGF0YQ=="}
REASONING = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "ZW5jcnlwdGVk"}


def openai(text='{"ok":true}', **fields):
    return httpx.Response(200, headers={"x-request-id": "req_123"}, json={
        "status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 20}, "output_tokens": 10},
    } | fields)


def anthropic(text='{"ok":true}', **fields):
    return httpx.Response(200, headers={"request-id": "req_456"}, json={
        "stop_reason": "end_turn", "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": 80, "cache_read_input_tokens": 20, "output_tokens": 10},
    } | fields)


def message(text='{"ok":true}'):
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


def text_block(text='{"ok":true}'):
    return {"type": "text", "text": text}


def denied(status=401, **error):
    return httpx.Response(status, json={"error": error})


async def connection(role="qa_runner"):
    return await psycopg.AsyncConnection.connect(
        host="127.0.0.1", port=registry.STAND["port"], dbname="vibe", user=role,
        password=registry.PASSWORDS[role], autocommit=True, row_factory=dict_row,
    )


async def invoke(task_id, participant, handler, **options):
    args = dict(purpose="plan", prompt=PROMPT, data=DATA, schema=SCHEMA, max_tokens=500)
    async with await connection() as conn:
        return await model_calls.call_model(
            conn, task_id=task_id, participant_id=participant, transport=httpx.MockTransport(handler), **(args | options),
        )


def call(task_id, user, handler, **options):
    return asyncio.run(invoke(task_id, user.me["id"], handler, **options))


def rejected(code, *args, **kwargs):
    with pytest.raises(Error) as exc:
        call(*args, **kwargs)
    assert exc.value.code == code
    return exc.value


def records(db):
    return db.execute("""
        SELECT state, reason, input_tokens, output_tokens, cost_usd FROM qa.model_calls ORDER BY id
    """).fetchall()


def test_success_and_first_report(db, user):
    task = create(db, user)

    def send(request):
        assert request.url == providers.ENDPOINTS["anthropic"]
        assert request.headers["anthropic-version"] == "2026-10-21" and "authorization" not in request.headers
        body = json.loads(request.content)
        assert set(body) == {"model", "system", "messages", "max_tokens", "output_config"}
        assert body["model"] == "claude-sonnet-5-6" and DATA["author"] not in body["system"]
        assert [item["role"] for item in body["messages"]] == ["user"]
        assert json.loads(body["messages"][0]["content"]) == DATA and body["max_tokens"] == 500
        assert body["output_config"] == {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}}
        assert db.execute("SELECT state, reserved_output FROM qa.model_calls").fetchall() == [("sent", 500)]
        return anthropic(content=[THINKING, text_block()])

    answer, record = call(task, user, send)
    assert answer == {"ok": True}
    assert record["request_id"] == "req_456" and record["price_version"] == providers.PRICE_VERSION == "2026-12-23"
    assert (record["provider"], record["model"]) == ("anthropic", "claude-sonnet-5-6")
    assert (record["input_price"], record["cached_price"], record["output_price"]) == (2, Decimal("0.10"), 10)
    assert record["cost_usd"] == PRIMARY_COST and record["cached_tokens"] == 20
    run = first_run(db, user, task)
    assert user.request("GET", run + "/report")["usage"] == {
        "cost_usd": 0.000262, "chat": None, "calls": [{
            "model": "claude-sonnet-5-6", "input_tokens": 100, "output_tokens": 10,
            "cost_usd": 0.000262, "outcome": "ok",
        }],
    }
    repeat = user.request("POST", run + "/repeat", {
        "environment": "stage", "version_no": 2, "expected_version": 1, "idempotency_key": "repeat-report",
    }, status=201)
    assert user.request("GET", f"/api/runs/{repeat['id']}/report")["usage"] == {"calls": [], "chat": None, "cost_usd": 0}


def test_unknown_cost_and_optional_explanation(db, user):
    task = create(db, user)
    call(task, user, lambda _: anthropic())
    call(task, user, lambda _: anthropic(usage={"output_tokens": 15}))
    run = first_run(db, user, task)
    rejected("invalid_response", task, user, lambda _: anthropic("{}"), purpose="explain")
    rejected("decision_not_allowed", task, user, lambda _: pytest.fail(), purpose="explain")
    assert user.request("GET", f"/api/tasks/{task}")["status"] == "ready"
    usage = user.request("GET", run + "/report")["usage"]
    assert usage["cost_usd"] is None and len(usage["calls"]) == 3
    assert usage["calls"][1]["input_tokens"] is None and usage["calls"][1]["cost_usd"] is None
    assert usage["calls"][2]["outcome"] == "failed"


@pytest.mark.parametrize("provider,response", [
    *(("openai", response) for response in (
        openai('{"ok":1}'), openai('{"ok":true,"extra":0}'), openai('{"ok":true,"ok":true}'), openai("не JSON"),
        openai(output=[{"type": "message", "content": [{"type": "refusal"}]}]), openai(status="incomplete"),
        openai(status="incomplete", output=[REASONING]),
    )),
    *(("anthropic", response) for response in (
        anthropic('{"ok":1}'), anthropic('{"ok":true,"extra":0}'), anthropic('{"ok":true,"ok":true}'),
        anthropic("не JSON"), anthropic(stop_reason="refusal", content=[]),
        anthropic(stop_reason="max_tokens", content=[THINKING]),
        anthropic('{"ok":', stop_reason="schema_enforcement_failed"),
    )),
])
def test_invalid_twice(db, user, monkeypatch, provider, response):
    if provider == "openai":
        monkeypatch.setattr(providers, "PRIMARY", providers.FALLBACK)
    task = create(db, user)
    requests = []

    def send(request):
        requests.append(json.loads(request.content)["instructions" if provider == "openai" else "system"])
        return response

    rejected("invalid_response", task, user, send)
    assert len(requests) == 2 and requests[0] != requests[1]
    cost = FALLBACK_COST if provider == "openai" else PRIMARY_COST
    assert [r[2:] for r in records(db)] == [(100, 10, cost)] * 2
    assert db.execute("SELECT status, reason, step FROM qa.tasks").fetchone() == ("failed", "invalid_response", "plan")


def test_addition_rejected(db, user):
    responses = iter([anthropic('{"additions":[{"scenario_id":"model-reload","reason":"текст"}]}'),
                      anthropic('{"additions":[]}')])
    schema = {
        "type": "object", "required": ["additions"], "additionalProperties": False,
        "properties": {"additions": {"type": "array", "items": {
            "type": "object", "required": ["scenario_id", "reason"], "additionalProperties": False,
            "properties": {"scenario_id": {"type": "string"}, "reason": {"type": "string"}},
        }}},
    }
    answer, _ = call(create(db, user), user, lambda _: next(responses), schema=schema,
                     validate=lambda obj: select_checks(changes(), additions=obj["additions"]))
    assert answer == {"additions": []}
    assert [r[:2] for r in records(db)] == [("failed", "addition_rejected"), ("ok", None)]


@pytest.mark.parametrize("response,reason", [
    (denied(), "authorization"), (denied(400, type="invalid_request_error"), "request_rejected"),
    (denied(529, type="overloaded_error"), "overloaded"), (denied(429, type="rate_limit_error"), "rate_limited"),
])
def test_fallback(db, user, response, reason):
    def send(request):
        if request.url.host == "api.anthropic.com":
            return response
        body = json.loads(request.content)
        assert request.url == providers.ENDPOINTS["openai"]
        assert request.headers["x-client-request-id"] == db.execute(
            "SELECT client_id::text FROM qa.model_calls WHERE state = 'sent'").fetchone()[0]
        assert set(body) == {"model", "store", "instructions", "input", "max_output_tokens", "reasoning",
                             "prompt_cache_options", "text"}
        assert body["model"] == "gpt-6.2-sol" and body["store"] is False and body["max_output_tokens"] == 500
        assert body["reasoning"] == {"effort": "medium"} and body["prompt_cache_options"] == {"mode": "explicit"}
        assert body["text"]["format"] == {"name": "answer", "type": "json_schema", "strict": True, "schema": SCHEMA}
        assert json.loads(body["input"]) == DATA and DATA["author"] not in body["instructions"]
        return openai(output=[REASONING, message()])

    answer, record = call(create(db, user), user, send)
    assert answer == {"ok": True} and record["request_id"] == "req_123"
    assert (record["provider"], record["model"], record["price_version"]) == ("openai", "gpt-6.2-sol", "2026-12-23")
    assert (record["input_price"], record["cached_price"], record["output_price"]) == (2, Decimal("0.10"), 10)
    assert records(db) == [("failed", reason, 0, 0, 0), ("ok", None, 100, 10, FALLBACK_COST)]


@pytest.mark.parametrize("model,response", [
    (providers.FALLBACK, denied(429, code="project_spend_limit_exceeded")),
    (providers.FALLBACK, denied(429, type="insufficient_quota")),
    (providers.PRIMARY, denied(400, message="You have reached your specified workspace API usage limits")),
    (providers.PRIMARY, denied(429, type="rate_limit_error", details={"error_code": "enforced_spend_limit_reached"})),
])
def test_provider_limit(db, user, monkeypatch, model, response):
    monkeypatch.setattr(providers, "PRIMARY", model)
    monkeypatch.setattr(providers, "FALLBACK", replace(model, name="other"))
    error = rejected("provider_limit", create(db, user), user, lambda _: response)
    assert error.response().status_code == 429
    assert records(db) == [("failed", "provider_limit", 0, 0, 0)]
    assert db.execute("SELECT reason FROM qa.tasks").fetchone() == ("provider_limit",)


def test_anthropic_rejection_and_refusal(db, user):
    refusal = anthropic(stop_reason="refusal", content=[], stop_details={"type": "refusal", "category": None})
    responses = iter([refusal, anthropic(content=[THINKING, text_block()])])
    call(create(db, user), user, lambda _: next(responses))
    assert [r[:2] for r in records(db)] == [("failed", "refusal"), ("ok", None)]
    assert providers.rejection("anthropic", 529, {"type": "overloaded_error"}) == "overloaded"
    assert providers.rejection("anthropic", 429, {"type": "rate_limit_error"}) == "rate_limited"


async def parallel(jobs):
    return await asyncio.gather(*jobs, return_exceptions=True)


def test_concurrent_last_call_and_ninth(db, user):
    task = create(db, user)
    for _ in range(7):
        call(task, user, lambda _: anthropic())
    started = []

    async def send(request):
        started.append(1)
        await asyncio.sleep(0.2)
        return anthropic()

    results = asyncio.run(parallel([invoke(task, user.me["id"], send) for _ in range(4)]))
    assert started == [1] and len(records(db)) == 8
    assert [e.code for e in results if isinstance(e, Error)] == ["model_limit"] * 3
    rejected("model_limit", task, user, lambda _: pytest.fail())


@pytest.mark.parametrize("scope", ["participant", "total"])
def test_daily_last_task(db, user, clients, scope):
    users = [user]
    if scope == "total":
        users.extend(clients().login() for _ in range(4))
        for other in users[1:4]:
            for _ in range(5):
                create(db, other)
    for _ in range(4):
        create(db, user)
    sent = []

    async def start(participant):
        task = "tsk_" + uuid4().hex
        async with await connection("qa_api") as conn, conn.transaction():
            await conn.execute(CREATE, (task, Jsonb(TARGET), "mock", participant))
            await asyncio.sleep(0.05)
        return await invoke(task, participant, lambda _: sent.append(task) or anthropic())

    results = asyncio.run(parallel([start(users[i % len(users)].me["id"]) for i in (0, -1, 0, -1)]))
    assert len(sent) == 1 and len(records(db)) == 1
    errors = [e for e in results if isinstance(e, Exception)]
    assert len(errors) == 3
    for error in errors:
        assert isinstance(error, psycopg.errors.CheckViolation) and error.diag.constraint_name == "task_quota"
        assert 0 < int(error.diag.message_detail) <= 86400
    limits = user.request("GET", "/api/overview")["limits"]
    assert limits["tasks"][scope + "_remaining"] == 0
    assert limits["chat_reply"] == {"participant_remaining": 5, "total_remaining": 20}


@pytest.mark.parametrize("scope", ["task", "participant", "total"])
def test_concurrent_token_reservations(db, user, clients, scope):
    participants = [user]
    if scope == "total":
        participants.extend(clients().login() for _ in range(4))
    jobs, started = [], []
    gate = asyncio.Event()
    allowed = {"task": 1, "participant": 3, "total": 14}[scope]

    async def send(request):
        started.append(request.url.host)
        await gate.wait()
        return anthropic()

    for person in participants:
        for index in range(4):
            if index == 0 or scope != "task":
                task = create(db, person)
            jobs.append(invoke(task, person.me["id"], send, data={"data": "x" * 86000}))

    async def check():
        pending = [asyncio.create_task(job) for job in jobs]
        try:
            async with asyncio.timeout(10):
                while sum(t.done() for t in pending) + len(started) < len(jobs):
                    await asyncio.sleep(0.01)
        finally:
            gate.set()
        return await asyncio.gather(*pending, return_exceptions=True)

    results = asyncio.run(check())
    assert len(started) == allowed
    assert [e.code for e in results if isinstance(e, Error)] == ["model_limit"] * (len(jobs) - allowed)
    call(task, person, lambda _: anthropic(), data={"data": "x" * 86000})


def test_midnight_and_paid(db, user, clients):
    other = clients().login()
    create(db, other)
    task = create(db, user)
    now = db.execute("SELECT statement_timestamp()").fetchone()[0].astimezone(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    db.execute("UPDATE qa.tasks SET created_at = %s WHERE id = %s", (midnight - timedelta(microseconds=1), task))
    db.execute("UPDATE access.settings SET paid_allowed = false")
    limits = user.request("GET", "/api/overview")["limits"]
    assert limits["tasks"] == {"participant_remaining": 5, "total_remaining": 19}
    assert not limits["paid_allowed"] and datetime.fromisoformat(limits["resets_at"]) == midnight + timedelta(days=1)
    db.execute("UPDATE qa.tasks SET created_at = %s WHERE id = %s", (midnight, task))
    assert user.request("GET", "/api/overview")["limits"]["tasks"] == {"participant_remaining": 4, "total_remaining": 18}
    db.execute("SET TIME ZONE 'Asia/Bangkok'")
    try:
        assert db.execute("SELECT * FROM qa.task_quota(%s, %s)", (user.me["id"], midnight)).fetchone() == (
            4, 18, midnight + timedelta(days=1),
        )
        assert db.execute("SELECT * FROM qa.task_quota(%s, %s)", (user.me["id"], midnight + timedelta(days=1))).fetchone() == (
            5, 20, midnight + timedelta(days=2),
        )
    finally:
        db.execute("RESET TIME ZONE")


@pytest.mark.parametrize("stage", ["before", "reserved", "retry", "fallback"])
def test_paid_stop_and_resume(db, user, monkeypatch, stage):
    task = create(db, user)
    sent = []

    def stop():
        db.execute("UPDATE access.settings SET paid_allowed = false")

    if stage == "before":
        stop()
    if stage == "reserved":
        original = model_calls.before_send

        async def paused(*args):
            assert records(db)[0][0] == "reserved"
            stop()
            return await original(*args)

        monkeypatch.setattr(model_calls, "before_send", paused)

    def send(request):
        sent.append(1)
        stop()
        return denied() if stage == "fallback" else anthropic("{}")

    rejected("paid_operations_stopped", task, user, send)
    assert len(sent) == int(stage in ("retry", "fallback"))
    if stage == "reserved":
        assert records(db)[0][:2] == ("cancelled", "paid_operations_stopped")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            registry.run("qa_runner", "UPDATE qa.model_calls SET state = 'failed' WHERE state = 'cancelled'")
        monkeypatch.setattr(model_calls, "before_send", original)
    elif stage == "before":
        assert records(db) == []
    db.execute("UPDATE access.settings SET paid_allowed = true")
    call(task, user, lambda _: anthropic())


@pytest.mark.parametrize("cause", ["disconnect", "timeout", "server"])
def test_unknown_and_reconciliation(db, user, monkeypatch, cause):
    task = create(db, user)
    monkeypatch.setattr(providers, "TIMEOUT", 0.2)

    async def send(request):
        if cause == "timeout":
            await asyncio.sleep(2)
        if cause == "server":
            return denied(500, type="api_error")
        raise httpx.ReadError("обрыв")

    rejected("outcome_unknown", task, user, send, data={"text": "a" * 71000})
    assert records(db) == [("unknown", "outcome_unknown", None, None, None)]
    assert db.execute("SELECT status, reason FROM qa.tasks").fetchone() == ("failed", "outcome_unknown")
    db.execute("UPDATE qa.tasks SET status = 'planning', version = version + 1, reason = NULL")
    rejected("outcome_unknown", task, user, lambda _: pytest.fail())
    with db.transaction():
        db.execute("SET LOCAL ROLE qa_owner")
        db.execute("UPDATE qa.model_calls SET reconciled_at = now()")
    rejected("model_limit", task, user, lambda _: pytest.fail(), data={"text": "b" * 71000})
    call(task, user, lambda _: anthropic())


def crash(port, password, task, participant, started):
    registry.STAND["port"] = port
    registry.PASSWORDS["qa_runner"] = password

    async def send(request):
        started.set()
        await asyncio.sleep(30)

    asyncio.run(invoke(task, participant, send))


def test_process_death(db, user):
    task = create(db, user)
    context = multiprocessing.get_context("spawn")
    started = context.Event()
    process = context.Process(target=crash, args=(
        registry.STAND["port"], registry.PASSWORDS["qa_runner"], task, user.me["id"], started,
    ))

    async def recover():
        async with await connection() as conn:
            await model_calls.recover_calls(conn)

    process.start()
    try:
        assert started.wait(10)
        asyncio.run(recover())
        assert records(db)[0][0] == "sent"
    finally:
        process.kill()
        process.join(5)
    asyncio.run(recover())
    rejected("outcome_unknown", task, user, lambda _: pytest.fail())
    assert records(db) == [("unknown", "outcome_unknown", None, None, None)]
    assert db.execute("SELECT status, reason FROM qa.tasks").fetchone() == ("failed", "outcome_unknown")


@pytest.mark.parametrize("action,reason", [
    ("cancel", "user_cancelled"), ("suspend", "access_suspended"), ("revoke", "access_revoked"),
])
def test_interrupt(db, user, monkeypatch, action, reason):
    task = create(db, user)
    monkeypatch.setattr(model_calls, "POLL_SECONDS", 0.03)
    stopped = []

    async def send(request):
        if action == "cancel":
            user.request("POST", f"/api/tasks/{task}/decisions", {
                "idempotency_key": "cancel-model", "action": "cancel", "expected_version": 1,
            })
        else:
            registry.set_state(user.credentials["login"], action)
            if action == "suspend":
                registry.set_state(user.credentials["login"], "resume")
        try:
            await asyncio.sleep(3)
            pytest.fail()
        except asyncio.CancelledError:
            stopped.append(True)
            raise

    rejected("decision_not_allowed", task, user, send)
    assert stopped == [True]
    assert records(db) == [("unknown", "outcome_unknown", None, None, None)]
    assert db.execute("SELECT status, reason FROM qa.tasks").fetchone() == ("cancelled", reason)


def test_configuration_secrets_and_owner(db, user, clients, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    task = create(db, user, "live")
    other = clients().login()
    monkeypatch.delenv("QA_ANTHROPIC_API_KEY", raising=False)
    rejected("forbidden_not_owner", task, other, lambda _: pytest.fail())
    rejected("model_configuration", task, user, lambda _: pytest.fail())
    secret = "test-" + uuid4().hex
    monkeypatch.setenv("QA_ANTHROPIC_API_KEY", secret)
    with monkeypatch.context() as patch:
        patch.setattr(providers, "PRIMARY", replace(providers.PRIMARY, input_price=None))
        rejected("model_configuration", task, user, lambda _: pytest.fail())
    assert records(db) == []

    def send(request):
        assert request.headers["x-api-key"] == secret and "authorization" not in request.headers
        return httpx.Response(401, headers={"request-id": secret}, json={"error": {"message": secret}})

    monkeypatch.delenv("QA_OPENAI_API_KEY", raising=False)
    error = rejected("model_configuration", task, user, send)
    run = first_run(db, user, task)
    values = [caplog.text, str(error), error.response().body.decode(), str(user.request("GET", run + "/report")),
              str(user.request("GET", "/api/overview")), str(user.request("GET", "/api/tasks"))]
    for table in ("model_calls", "tasks", "events", "action_log"):
        values.append(str(db.execute(f"SELECT * FROM qa.{table}").fetchall()))
    for value in values:
        assert secret not in value and PROMPT not in value and DATA["author"] not in value


def test_task_quota_api_error(db, user, monkeypatch):
    for _ in range(5):
        create(db, user)

    async def create_task(conn, session, object_id, body):
        await conn.execute(CREATE, ("tsk_excess", Jsonb(TARGET), "mock", session.actor.id))

    monkeypatch.setattr(actions, "create_task", create_task)
    with user.connect("POST", "/api/tasks", {
        "kind": "text", "environment": "stage", "version_no": 2, "text": "Тест", "idempotency_key": "new-task",
    }) as response:
        assert response.status == 429 and json.loads(response.read())["code"] == "quota_exceeded"
        assert 0 < int(response.getheader("Retry-After")) <= 86400
    assert db.execute("SELECT count(*) FROM qa.tasks").fetchone() == (5,)
    assert db.execute("SELECT result, reason FROM qa.action_log").fetchone() == ("denied", "quota_exceeded")


def test_unavailable_before_send(db, user, monkeypatch):
    task = create(db, user)
    original = model_calls.before_send

    async def unavailable(*args):
        db.execute("REVOKE EXECUTE ON FUNCTION access.paid_operations_allowed() FROM qa_runner")
        try:
            return await original(*args)
        finally:
            db.execute("GRANT EXECUTE ON FUNCTION access.paid_operations_allowed() TO qa_runner")

    monkeypatch.setattr(model_calls, "before_send", unavailable)
    rejected("access_unavailable", task, user, lambda _: pytest.fail())
    assert records(db) == [("cancelled", "access_unavailable", None, None, None)]
    assert db.execute("SELECT status FROM qa.tasks").fetchone() == ("planning",)


def test_crash_before_send(db, user, monkeypatch):
    task = create(db, user)

    async def interrupt(*args):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(model_calls, "before_send", interrupt)
        with pytest.raises(asyncio.CancelledError):
            call(task, user, lambda _: pytest.fail())
    assert records(db)[0][0] == "reserved"
    rejected("outcome_unknown", task, user, lambda _: pytest.fail())
    assert records(db) == [("unknown", "outcome_unknown", None, None, None)]
    assert db.execute("SELECT status, reason FROM qa.tasks").fetchone() == ("failed", "outcome_unknown")


def test_fallback_requires_price_and_key(db, user, monkeypatch, caplog):
    task = create(db, user, "live")
    primary, fallback = "primary-" + uuid4().hex, "fallback-" + uuid4().hex
    monkeypatch.setenv("QA_ANTHROPIC_API_KEY", primary)
    monkeypatch.setenv("QA_OPENAI_API_KEY", fallback)

    def send(request):
        if request.url.host == "api.anthropic.com":
            assert request.headers["x-api-key"] == primary and "authorization" not in request.headers
            return httpx.Response(401)
        assert request.headers["authorization"] == "Bearer " + fallback and "x-api-key" not in request.headers
        return denied(403, message=fallback)

    with monkeypatch.context() as patch:
        patch.setattr(providers, "FALLBACK", replace(providers.FALLBACK, output_price=None))
        rejected("model_configuration", task, user, send)
        assert len(records(db)) == 1
    error = rejected("model_unavailable", task, user, send)
    assert [r[:2] for r in records(db)] == [("failed", "authorization")] * 3
    for key in (primary, fallback):
        assert key not in caplog.text + str(error) + str(db.execute("SELECT * FROM qa.model_calls").fetchall())


@pytest.mark.parametrize("provider,usage,expected", [
    ("openai", {"input_tokens": 7, "output_tokens": 10, "input_tokens_details": {"cached_tokens": 8}}, (7, 10, None)),
    ("openai", {"input_tokens": 100, "output_tokens": 10,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 60}}, (100, 10, None)),
    ("openai", {"input_tokens": 100, "output_tokens": 10,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": None}}, (100, 10, None)),
    ("openai", {"input_tokens": 100, "output_tokens": 10, "input_tokens_details": None}, (100, 10, None)),
    ("openai", {"input_tokens": 100, "output_tokens": 10,
                "input_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 7}}, (100, 10, FALLBACK_COST)),
    ("anthropic", {"input_tokens": 40, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 60,
                   "output_tokens": 10}, (100, 10, None)),
    ("anthropic", {"input_tokens": 80, "cache_read_input_tokens": None, "output_tokens": 10}, (None, 10, None)),
    ("anthropic", {"input_tokens": 80, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 0,
                   "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0},
                   "output_tokens": 10, "output_tokens_details": {"thinking_tokens": 7}}, (100, 10, PRIMARY_COST)),
])
def test_cache_usage_cost(db, user, monkeypatch, provider, usage, expected):
    if provider == "openai":
        monkeypatch.setattr(providers, "PRIMARY", providers.FALLBACK)
    respond = openai if provider == "openai" else anthropic
    call(create(db, user), user, lambda _: respond(usage=usage))
    assert records(db) == [("ok", None, *expected)]


@pytest.mark.parametrize("provider,response", [
    ("anthropic", anthropic(content=[text_block()])),
    ("anthropic", anthropic(content=[THINKING, text_block()])),
    ("anthropic", anthropic(content=[THINKING, REDACTED, THINKING, text_block()])),
    ("openai", openai(output=[message()])),
    ("openai", openai(output=[REASONING, message()])),
    ("openai", openai(output=[REASONING, REASONING, message()])),
])
def test_reasoning_before_single_answer(db, user, monkeypatch, provider, response):
    if provider == "openai":
        monkeypatch.setattr(providers, "PRIMARY", providers.FALLBACK)
    answer, record = call(create(db, user), user, lambda _: response)
    assert answer == {"ok": True} and record["state"] == "ok"
    assert records(db) == [("ok", None, 100, 10, FALLBACK_COST if provider == "openai" else PRIMARY_COST)]
    stored = str(db.execute("SELECT * FROM qa.model_calls").fetchall()) + str(db.execute("SELECT * FROM qa.events").fetchall())
    for value in (THINKING["signature"], REDACTED["data"], REASONING["encrypted_content"], REASONING["id"]):
        assert value not in stored


def schema_nodes(node, depth=1):
    yield node, depth
    for child in node.get("properties", {}).values():
        yield from schema_nodes(child, depth + 1)
    if "items" in node:
        yield from schema_nodes(node["items"], depth + 1)
    for child in node.get("anyOf", []):
        yield from schema_nodes(child, depth)


@pytest.mark.parametrize("schema,limit", [
    (planner.SCHEMA, planner.MAX_TOKENS), (generator.RESEARCH_SCHEMA, generator.RESEARCH_TOKENS),
    (generator.SCHEMA, generator.MAX_TOKENS), (explain.SCHEMA, explain.MAX_TOKENS),
])
def test_step_schemas_follow_strict_output_rules(schema, limit):
    providers.validator(schema)
    assert schema["type"] == "object" and "anyOf" not in schema and limit <= 12000
    unions = 0
    for node, depth in schema_nodes(schema):
        assert set(node) <= {"type", "properties", "required", "additionalProperties", "items", "enum", "anyOf"}
        assert depth <= 10 and not ("anyOf" in node and {"type", "properties"} & set(node))
        if node.get("type") == "object":
            assert node["additionalProperties"] is False
            assert len(node["required"]) == len(set(node["required"])) and set(node["required"]) == set(node["properties"])
        unions += isinstance(node.get("type"), list) or "anyOf" in node
    assert unions <= 16


def test_bad_schema_and_invalid_token_limit(db, user):
    task = create(db, user)
    rejected("model_configuration", task, user, lambda _: pytest.fail(), schema={"type": "object", "required": 1})
    for value in (0, -1, True):
        rejected("validation_error", task, user, lambda _: pytest.fail(), max_tokens=value)
    assert not records(db)


@pytest.mark.parametrize("lose_first", [False, True])
def test_pending_between_recovery_and_reservation(db, user, monkeypatch, lose_first):
    task = create(db, user)
    participant = user.me["id"]
    sent, recovered, proceed, finish_first = (asyncio.Event() for _ in range(4))
    requests = []
    recover = model_calls.recover_calls

    async def send(request):
        requests.append(request.url.host)
        if len(requests) == 1:
            sent.set()
            await finish_first.wait()
        return anthropic()

    async def pause_after_recovery(conn, task_id):
        await recover(conn, task_id)
        recovered.set()
        await proceed.wait()

    async def check():
        async with asyncio.timeout(10):
            first = asyncio.create_task(invoke(task, participant, send))
            await sent.wait()
            monkeypatch.setattr(model_calls, "recover_calls", pause_after_recovery)
            second = asyncio.create_task(invoke(task, participant, send))
            await recovered.wait()
            assert records(db) == [("sent", None, None, None, None)]
            if lose_first:
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            proceed.set()
            with pytest.raises(Error) as exc:
                await second
            assert exc.value.code == "decision_not_allowed"
            assert len(requests) == 1
            async with await connection() as conn:
                await recover(conn)
            if lose_first:
                assert records(db) == [("unknown", "outcome_unknown", None, None, None)]
                assert db.execute("SELECT status, reason FROM qa.tasks").fetchone() == ("failed", "outcome_unknown")
                with pytest.raises(Error) as exc:
                    await invoke(task, participant, send)
                assert exc.value.code == "outcome_unknown"
            else:
                assert records(db)[0][0] == "sent"
                finish_first.set()
                answer, record = await first
                assert answer == {"ok": True} and record["state"] == "ok"

    asyncio.run(check())
    assert len(requests) == 1 and len(records(db)) == 1


def test_runner_cannot_erase_unknown_cost(db, user):
    task = create(db, user)

    def disconnect(request):
        raise httpx.ReadError("обрыв")

    rejected("outcome_unknown", task, user, disconnect, data={"text": "a" * 71000})
    with registry.connect("qa_runner") as runner:
        for change in ("state = 'cancelled'", "input_tokens = 0, cached_tokens = 0, output_tokens = 0",
                       "reason = 'request_rejected'", "reconciled_at = now()"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                runner.execute(f"UPDATE qa.model_calls SET {change} WHERE state = 'unknown'")
    assert records(db) == [("unknown", "outcome_unknown", None, None, None)]
    with pytest.raises(psycopg.errors.UniqueViolation) as exc:
        registry.run("qa_runner", """
            INSERT INTO qa.model_calls (task_id, task_version, participant_id, purpose, provider, model,
                                        price_version, input_price, cached_price, output_price, reserved_input, reserved_output)
            SELECT task_id, task_version, participant_id, purpose, provider, model,
                   price_version, input_price, cached_price, output_price, reserved_input, reserved_output
            FROM qa.model_calls WHERE state = 'unknown'
        """)
    assert exc.value.diag.constraint_name == "pending_model_call"
    db.execute("UPDATE qa.tasks SET status = 'planning', version = version + 1, reason = NULL")
    rejected("outcome_unknown", task, user, lambda _: pytest.fail())
    with db.transaction():
        db.execute("SET LOCAL ROLE qa_owner")
        result = db.execute("""
            UPDATE qa.model_calls SET reconciled_at = now(), input_tokens = 100, cached_tokens = 20, output_tokens = 10
            WHERE state = 'unknown' RETURNING state, reconciled_at IS NOT NULL, cost_usd
        """).fetchone()
        assert result == ("unknown", True, PRIMARY_COST)
    call(task, user, lambda _: anthropic(), data={"text": "b" * 71000})
    with registry.connect("qa_runner") as runner:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            runner.execute("UPDATE qa.model_calls SET output_tokens = 0 WHERE state = 'ok'")
    assert [r[4] for r in records(db)] == [PRIMARY_COST] * 2


def test_runner_cannot_cancel_sent_or_failed(db, user):
    task = create(db, user)

    def send(request):
        with registry.connect("qa_runner") as runner:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                runner.execute("""
                    UPDATE qa.model_calls SET state = 'cancelled', finished_at = now(), reason = 'user_cancelled'
                    WHERE state = 'sent'
                """)
        return denied()

    rejected("model_unavailable", task, user, send)
    assert records(db) == [("failed", "authorization", 0, 0, 0)] * 2
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        registry.run("qa_runner", "UPDATE qa.model_calls SET state = 'cancelled' WHERE state = 'failed'")


@pytest.mark.parametrize("provider,response", [
    ("openai", httpx.Response(200, json={"status": "completed"})),
    ("openai", openai(output=[])),
    ("openai", openai(output=[{"type": "message"}])),
    ("openai", openai(output=[{"type": "message", "content": []}])),
    ("openai", openai(output=[{"type": "message", "content": [{"type": "output_text"}]}])),
    ("openai", openai(output=[{"type": 1}, {"type": "message", "content": [{"type": "refusal"}]}])),
    ("openai", openai(None)),
    ("openai", openai(42)),
    ("openai", openai(status="failed")),
    ("openai", openai(output=[REASONING])),
    ("openai", openai(output=[message(), REASONING])),
    ("openai", openai(output=[message(), message()])),
    ("openai", openai(output=[{"type": "web_search_call", "id": "ws_1", "status": "completed"}, message()])),
    ("openai", openai(output=[REASONING, message() | {"content": [message()["content"][0]] * 2}])),
    ("openai", openai(output=[REASONING, "текст", message()])),
    ("anthropic", httpx.Response(200, json={"stop_reason": "end_turn"})),
    ("anthropic", anthropic(content=[])),
    ("anthropic", anthropic(content={"type": "text", "text": "{}"})),
    ("anthropic", anthropic(content=[{"type": "text"}])),
    ("anthropic", anthropic(content=[{"type": "text", "text": None}])),
    ("anthropic", anthropic(content=[{"type": "text", "text": {"ok": True}}])),
    ("anthropic", anthropic(content=[THINKING])),
    ("anthropic", anthropic(content=[text_block(), THINKING])),
    ("anthropic", anthropic(content=[text_block(), text_block()])),
    ("anthropic", anthropic(content=[{"type": "tool_use", "id": "toolu_1", "name": "answer", "input": {}}, text_block()])),
    ("anthropic", anthropic(content=[THINKING, "текст", text_block()])),
    ("anthropic", anthropic(stop_reason="tool_use")),
    ("anthropic", anthropic(stop_reason="pause_turn")),
])
def test_damaged_provider_envelope(db, user, monkeypatch, provider, response):
    if provider == "openai":
        monkeypatch.setattr(providers, "PRIMARY", providers.FALLBACK)
    task = create(db, user)
    requests = []

    def send(request):
        requests.append(request.url)
        return response

    rejected("outcome_unknown", task, user, send)
    rejected("outcome_unknown", task, user, send)
    assert requests == [providers.ENDPOINTS[provider]]
    assert records(db) == [("unknown", "outcome_unknown", None, None, None)]
    assert db.execute("SELECT reserved_input > 0, reserved_output FROM qa.model_calls").fetchone() == (True, 500)
    assert db.execute("SELECT status, reason FROM qa.tasks").fetchone() == ("failed", "outcome_unknown")


@pytest.mark.parametrize("response", [
    anthropic(stop_reason="max_tokens"), anthropic("{}"), anthropic(content=[THINKING, text_block("{}")]),
])
def test_anthropic_invalid_content_retries_once(db, user, response):
    rejected("invalid_response", create(db, user), user, lambda _: response)
    assert records(db) == [("failed", "invalid_response", 100, 10, PRIMARY_COST)] * 2


def test_reserved_blocks_only_same_task(db, user, monkeypatch):
    task, other = create(db, user), create(db, user)
    participant = user.me["id"]
    reserved, proceed = asyncio.Event(), asyncio.Event()
    original = model_calls.before_send

    async def pause(conn, task_id, version, call_id, *rest):
        if task_id == task:
            reserved.set()
            await proceed.wait()
        return await original(conn, task_id, version, call_id, *rest)

    monkeypatch.setattr(model_calls, "before_send", pause)

    async def check():
        async with asyncio.timeout(10):
            first = asyncio.create_task(invoke(task, participant, lambda _: anthropic()))
            await reserved.wait()
            with pytest.raises(Error) as exc:
                await invoke(task, participant, lambda _: pytest.fail())
            assert exc.value.code == "decision_not_allowed"
            await invoke(other, participant, lambda _: anthropic())
            assert [row[0] for row in records(db)] == ["reserved", "ok"]
            proceed.set()
            await first

    asyncio.run(check())
    assert [row[0] for row in records(db)] == ["ok", "ok"]
