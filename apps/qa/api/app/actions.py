import math
from uuid import uuid4

from fastapi import Request, Response
from psycopg.errors import CheckViolation
from psycopg.types.json import Jsonb

from app import queries
from app.auth import Session
from app.db import access_timeout, one
from app.errors import Error
from app.schemas import Action, Plan, Test


async def log_action(conn, user, action, object_id, result, error=None):
    await conn.execute("""
        INSERT INTO qa.action_log (operation_id, profile_id, display_name, action, object_id, result, reason)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
    """, (
        error.operation_id if error else "op_" + uuid4().hex, user.actor.id, user.actor.display_name,
        action, object_id, result, error.code if error else None,
    ))


async def perform(request: Request, body: Action, operation):
    user = request.state.user
    status = request.scope["route"].status_code or 200
    action = getattr(body, "action", operation.__name__)
    object_id = request.path_params.get("id")
    key = (user.actor.id, body.idempotency_key)
    path = request.url.path
    data = body.model_dump()
    async with request.app.state.pool.connection() as conn:
        try:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))", key)
                prior = await one(conn, """
                    SELECT * FROM qa.accepted_actions WHERE profile_id = %s AND idempotency_key = %s
                """, key)
                if prior:
                    if (prior["method"], prior["path"], prior["body"]) != (request.method, path, data):
                        raise Error("idempotency_conflict")
                    return Response(prior["response"], prior["http_status"], media_type="application/json")
                try:
                    result = await operation(conn, user, object_id, body)
                except CheckViolation as exc:
                    if exc.diag.constraint_name != "task_quota":
                        raise
                    raise Error("quota_exceeded", int(exc.diag.message_detail)) from None
                response = result.model_dump_json()
                await conn.execute("""
                    INSERT INTO qa.accepted_actions
                        (profile_id, idempotency_key, method, path, body, http_status, response)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                """, (*key, request.method, path, Jsonb(data), status, response))
                await log_action(conn, user, action, result.id, "accepted")
        except Error as exc:
            await log_action(conn, user, action, object_id, "denied", exc)
            raise
    return Response(response, status, media_type="application/json")


async def event(conn, user, task_id, kind, object_id, status, detail):
    await conn.execute("SELECT qa.append_event(%s, %s, %s, %s, %s, %s)", (
        task_id, kind, object_id, status, Jsonb(user.actor.model_dump()) if user else None, detail,
    ))


def check_version(obj, body):
    if obj.version != body.expected_version:
        raise Error("version_mismatch")


async def target_for(conn, body):
    async with access_timeout():
        await conn.execute(
            "SELECT pg_advisory_xact_lock_shared(hashtext('environments.' || %s))", (body.environment,)
        )
    env = await queries.environment(conn, body.environment)
    if env.target and env.target.version_no != body.version_no:
        raise Error("version_mismatch")
    if env.status != "ready":
        raise Error("environment_unavailable")
    return Jsonb(env.target.model_dump())


async def check_paid(conn):
    async with access_timeout():
        paid = await one(conn, "SELECT access.paid_operations_allowed() AS allowed")
    if paid["allowed"] is None:
        raise Error("access_unavailable")
    if not paid["allowed"]:
        raise Error("paid_operations_stopped")


async def check_chat_quota(conn, user):
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('qa.chat-reply'))")
    await check_paid(conn)
    usage = await one(conn, queries.CHAT_QUOTA, (user.actor.id,))
    if not usage["total_remaining"] or not usage["participant_remaining"]:
        raise Error("quota_exceeded", max(1, math.ceil(usage["remaining"])))
    return usage["reserved_at"]


async def enqueue(conn, user, run_id, test_id, target, scenario_id, source=None):
    reserved_at = await check_chat_quota(conn, user) if scenario_id == "chat-reply" else None
    result = await conn.execute("""
        INSERT INTO qa.runs (
            id, task_id, test_id, plan_version, source_run_id, initiator_id, initiator_name,
            suspension_seq, target, test_sha, file_sha256, image, playwright, chromium, created_at
        )
        SELECT %s, t.task_id, t.id, t.plan_version, %s, %s, %s, %s, %s,
               p.test_sha, t.file_sha256, %s, %s, %s, coalesce(%s, statement_timestamp())
        FROM qa.tests t JOIN qa.plans p ON p.task_id = t.task_id AND p.version = t.plan_version
        WHERE t.id = %s AND t.status = 'verified' AND p.status = 'approved'
    """, (
        run_id, source.id if source else None, user.actor.id, user.actor.display_name, user.suspension_seq,
        target, source.image if source else None, source.playwright if source else None,
        source.chromium if source else None, reserved_at, test_id,
    ))
    if not result.rowcount:
        raise Error("decision_not_allowed")
    return await queries.run(conn, run_id)


async def create_task(conn, user: Session, object_id, body):
    if body.kind == "text":
        raise Error("decision_not_allowed")
    saved = await one(conn, "SELECT * FROM qa.saved_scenarios WHERE scenario_id = %s", (body.scenario_id,))
    if not saved or saved["test_sha"] != body.test_sha:
        raise Error("version_mismatch")
    target = await target_for(conn, body)
    task_id, test_id, run_id = "tsk_" + uuid4().hex, "tst_" + uuid4().hex, "run_" + uuid4().hex
    await conn.execute("""
        INSERT INTO qa.tasks (
            id, author_id, author_name, suspension_seq, kind, scenario_id, target, mode,
            status, plan_version, test_id, first_run_id
        ) VALUES (%s, %s, %s, %s, 'saved', %s, %s, 'none', 'ready', 1, %s, %s)
    """, (
        task_id, user.actor.id, user.actor.display_name, user.suspension_seq,
        body.scenario_id, target, test_id, run_id,
    ))
    plan = await one(conn, """
        INSERT INTO qa.plans (
            task_id, version, status, approved_by, approved_at, target,
            test_sha, rules_sha, diff_known, criteria, checks, data
        ) VALUES (%s, 1, 'approved', %s, statement_timestamp(), %s, %s, %s, %s, %s, %s, %s)
        RETURNING *
    """, (
        task_id, Jsonb(user.actor.model_dump()), target, saved["test_sha"], saved["rules_sha"],
        saved["diff_known"], Jsonb(saved["criteria"]), Jsonb(saved["checks"]), Jsonb(saved["data"]),
    ))
    Plan.model_validate(plan)
    test = await one(conn, """
        INSERT INTO qa.tests (
            id, task_id, plan_version, scenario_id, status, path, file_sha256,
            assertions, structure_ok, review_reason, checked_at
        ) VALUES (%s, %s, 1, %s, 'verified', %s, %s, %s, true, 'Проверенный тест из каталога.', statement_timestamp())
        RETURNING *
    """, (test_id, task_id, body.scenario_id, saved["path"], saved["file_sha256"], Jsonb(saved["assertions"])))
    Test.model_validate(test)
    await enqueue(conn, user, run_id, test_id, target, body.scenario_id)
    await event(conn, user, task_id, "task_created", task_id, "ready", "Выбран сохранённый сценарий.")
    await event(conn, user, task_id, "plan_changed", task_id + "/1", "approved", "Выбран фиксированный план.")
    await event(conn, user, task_id, "test_changed", test_id, "verified", "Сохранён проверенный тест.")
    await event(conn, user, task_id, "run_created", run_id, "queued", "Первый запуск.")
    return await queries.task(conn, task_id)


async def decide_task(conn, user, task_id, body):
    task = await queries.task(conn, task_id, lock=True)
    if task.author.id != user.actor.id:
        raise Error("forbidden_not_owner")
    check_version(task, body)
    if hasattr(body, "plan_version") and body.plan_version != task.plan_version:
        raise Error("version_mismatch")
    if body.action != "cancel" or task.cancel or task.first_run_id or task.status in ("ready", "cancelled"):
        raise Error("decision_not_allowed")
    await cancel_task(conn, task, "user_cancelled", user)
    return await queries.task(conn, task_id)


async def cancel_task(conn, task, reason, user=None):
    task_id = task.id
    await conn.execute("""
        INSERT INTO qa.cancellations (task_id, actor, reason) VALUES (%s, %s, %s)
    """, (task_id, Jsonb(user.actor.model_dump()) if user else None, reason))
    await event(conn, user, task_id, "cancel_requested", task_id, task.status, reason)
    plan = await one(conn, """
        UPDATE qa.plans SET status = 'superseded'
        WHERE task_id = %s AND version = %s AND status IN ('proposed', 'approved') RETURNING version
    """, (task_id, task.plan_version))
    if plan:
        await event(conn, user, task_id, "plan_changed", f"{task_id}/{task.plan_version}", "superseded", "Задача отменена.")
    await conn.execute("""
        UPDATE qa.tasks SET version = version + 2, status = 'cancelled', reason = %s,
               updated_at = clock_timestamp(), step = NULL, question = NULL WHERE id = %s
    """, (reason, task_id))
    await event(conn, user, task_id, "task_changed", task_id, "cancelled", reason)


async def cancel_run(conn, user, run_id, body):
    run = await queries.run(conn, run_id, lock=True)
    if run.initiator.id != user.actor.id:
        raise Error("forbidden_not_initiator")
    check_version(run, body)
    if run.cancel or run.status in ("finished", "cancelled"):
        raise Error("decision_not_allowed")
    await conn.execute("""
        INSERT INTO qa.cancellations (run_id, actor, reason) VALUES (%s, %s, 'user_cancelled')
    """, (run_id, Jsonb(user.actor.model_dump())))
    await event(conn, user, run.task_id, "cancel_requested", run_id, run.status, "user_cancelled")
    if run.status == "queued":
        await conn.execute("""
            UPDATE qa.runs SET version = version + 2, status = 'cancelled', finished_at = clock_timestamp(),
                   reasons = array_append(reasons, 'user_cancelled') WHERE id = %s
        """, (run_id,))
        await event(conn, user, run.task_id, "run_changed", run_id, "cancelled", "user_cancelled")
    else:
        await conn.execute("UPDATE qa.runs SET version = version + 1 WHERE id = %s", (run_id,))
    return await queries.run(conn, run_id)


async def repeat_run(conn, user, run_id, body):
    source = await queries.run(conn, run_id, lock=True)
    check_version(source, body)
    if source.status not in ("finished", "cancelled"):
        raise Error("decision_not_allowed")
    target = await target_for(conn, body)
    test = await one(conn, "SELECT scenario_id FROM qa.tests WHERE id = %s", (source.test_id,))
    run = await enqueue(conn, user, "run_" + uuid4().hex, source.test_id, target, test["scenario_id"], source)
    await event(conn, user, run.task_id, "run_created", run.id, "queued", "Повторная проверка.")
    return run


async def confirm_publication(conn, user, run_id, body):
    run = await queries.run(conn, run_id, lock=True)
    task = await queries.task(conn, run.task_id)
    if task.author.id != user.actor.id:
        raise Error("forbidden_not_owner")
    check_version(run, body)
    raise Error("decision_not_allowed")


async def retry_publication(conn, user, publication_id, body):
    raise Error("not_found")
