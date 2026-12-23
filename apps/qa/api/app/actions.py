import math
import os
from uuid import uuid4

from fastapi import Request, Response
from psycopg.errors import CheckViolation
from psycopg.types.json import Jsonb

from app import queries
from app.auth import Session
from app.db import access_timeout, many, one
from app.errors import Error
from app.schemas import Action, Plan, Test

MODES = ("mock", "live")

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


async def create_text_task(conn, user, body):
    await check_paid(conn)
    target = await target_for(conn, body)
    task_id = "tsk_" + uuid4().hex
    await conn.execute("""
        INSERT INTO qa.tasks (id, author_id, author_name, suspension_seq, kind, text, target, mode, status, step)
        VALUES (%s, %s, %s, %s, 'text', %s, %s, %s, 'planning', 'plan')
    """, (task_id, user.actor.id, user.actor.display_name, user.suspension_seq, body.text, target, model_mode()))
    await event(conn, user, task_id, "task_created", task_id, "planning", "Задача по тексту.")
    return await queries.task(conn, task_id)


def model_mode():
    mode = os.environ.get("QA_MODEL_MODE", "mock")
    if mode not in MODES:
        raise Error("model_configuration")
    return mode


async def create_task(conn, user: Session, object_id, body):
    if body.kind == "text":
        return await create_text_task(conn, user, body)
    selected = [item for item in body.scenario_ids if item != "smoke"] or ["smoke"]
    saved = await many(conn, """
        SELECT * FROM qa.saved_scenarios WHERE scenario_id = ANY(%s) AND test_sha = %s ORDER BY scenario_id
    """, (body.scenario_ids, body.test_sha))
    if len(saved) != len(body.scenario_ids):
        raise Error("version_mismatch")
    saved = [item for item in saved if item["scenario_id"] in selected]
    target = await target_for(conn, body)
    task_id, run_id = "tsk_" + uuid4().hex, "run_" + uuid4().hex
    test_ids = ["tst_" + uuid4().hex for _ in saved]
    test_id, scenario_id = test_ids[0], saved[0]["scenario_id"]
    checks = Jsonb(list({check["scenario_id"]: check for item in saved for check in item["checks"]}.values()))
    await conn.execute("""
        INSERT INTO qa.tasks (
            id, author_id, author_name, suspension_seq, kind, scenario_id, target, mode,
            status, plan_version, test_id, first_run_id
        ) VALUES (%s, %s, %s, %s, 'saved', %s, %s, 'none', 'ready', 1, %s, %s)
    """, (
        task_id, user.actor.id, user.actor.display_name, user.suspension_seq,
        scenario_id, target, test_id, run_id,
    ))
    plan = await one(conn, """
        INSERT INTO qa.plans (
            task_id, version, status, approved_by, approved_at, target,
            test_sha, rules_sha, diff_known, criteria, checks, data, blocks_if_missing
        ) VALUES (%s, 1, 'approved', %s, statement_timestamp(), %s, %s, %s, %s, %s, %s, %s, qa.required_checks(%s))
        RETURNING *
    """, (
        task_id, Jsonb(user.actor.model_dump()), target, body.test_sha, saved[0]["rules_sha"],
        all(item["diff_known"] for item in saved), Jsonb([row for item in saved for row in item["criteria"]]), checks,
        Jsonb({key: value for item in saved for key, value in item["data"].items()}), checks,
    ))
    Plan.model_validate(plan)
    for id_, item in zip(test_ids, saved):
        test = await one(conn, f"""
            INSERT INTO qa.tests (
                id, task_id, plan_version, scenario_id, status, path, file_sha256,
                assertions, structure_ok, review_reason, checked_at
            ) VALUES (%s, %s, 1, %s, 'verified', %s, %s, %s, true, 'Проверенный тест из каталога.', statement_timestamp())
            RETURNING {queries.TEST_COLUMNS}
        """, (id_, task_id, item["scenario_id"], item["path"], item["file_sha256"], Jsonb(item["assertions"])))
        Test.model_validate(test)
    await enqueue(conn, user, run_id, test_id, target, scenario_id)
    await event(conn, user, task_id, "task_created", task_id, "ready", "Выбран сохранённый сценарий."
                if len(saved) == 1 else f"Выбран набор сценариев: {', '.join(item['scenario_id'] for item in saved)}.")
    await event(conn, user, task_id, "plan_changed", task_id + "/1", "approved", "Выбран фиксированный план.")
    for id_ in test_ids:
        await event(conn, user, task_id, "test_changed", id_, "verified", "Сохранён проверенный тест.")
    await event(conn, user, task_id, "run_created", run_id, "queued", "Первый запуск.")
    return await queries.task(conn, task_id)


async def decide_task(conn, user, task_id, body):
    task = await queries.task(conn, task_id, lock=True)
    if task.author.id != user.actor.id:
        raise Error("forbidden_not_owner")
    check_version(task, body)
    if hasattr(body, "plan_version") and body.plan_version != task.plan_version:
        raise Error("version_mismatch")
    if task.cancel or task.first_run_id or task.status in ("ready", "cancelled"):
        raise Error("decision_not_allowed")
    if body.action == "cancel":
        await cancel_task(conn, task, "user_cancelled", user)
    elif task.kind != "text" or (await one(conn, "SELECT suspension_seq FROM qa.tasks WHERE id = %s", (task_id,))
                                 )["suspension_seq"] != user.suspension_seq:
        raise Error("decision_not_allowed")
    elif body.action == "answer" and task.status == "needs_input":
        await supersede(conn, user, task, "Получен ответ автора.")
        await replan(conn, user, task, "answer", body.text, "Получен ответ автора.")
    elif body.action == "revise" and task.status == "awaiting_approval":
        await supersede(conn, user, task, "Правка автора.")
        await replan(conn, user, task, "revise", body.text, "Получена правка плана.")
    elif body.action == "approve" and task.status == "awaiting_approval":
        await approve(conn, user, task)
    elif body.action == "retry" and task.status == "failed":
        await retry(conn, user, task)
    elif body.action == "reconcile" and task.status == "failed":
        await reconcile(conn, user, task)
    else:
        raise Error("decision_not_allowed")
    return await queries.task(conn, task_id)


async def supersede(conn, user, task, detail):
    plan = await one(conn, """
        UPDATE qa.plans SET status = 'superseded'
        WHERE task_id = %s AND version = %s AND status IN ('proposed', 'approved') RETURNING version
    """, (task.id, task.plan_version))
    if plan:
        await event(conn, user, task.id, "plan_changed", f"{task.id}/{plan['version']}", "superseded", detail)


async def replan(conn, user, task, action, text, detail):
    await conn.execute("""
        UPDATE qa.tasks SET status = 'planning', step = 'plan', question = NULL, reason = NULL, plan_version = NULL,
               test_id = NULL, version = version + 1, updated_at = clock_timestamp(),
               history = history || jsonb_build_array(jsonb_build_object(
                   'action', %s::text, 'text', %s::text, 'actor', %s::jsonb, 'at', statement_timestamp(),
                   'question', %s::text, 'plan_version', %s::integer))
        WHERE id = %s
    """, (action, text, Jsonb(user.actor.model_dump()), task.question, task.plan_version, task.id))
    await event(conn, user, task.id, "task_changed", task.id, "planning", detail)


async def approve(conn, user, task):
    plan = await one(conn, """
        UPDATE qa.plans SET status = 'approved', approved_by = %s, approved_at = statement_timestamp()
        WHERE task_id = %s AND version = %s AND status = 'proposed' RETURNING version
    """, (Jsonb(user.actor.model_dump()), task.id, task.plan_version))
    if not plan:
        raise Error("decision_not_allowed")
    await event(conn, user, task.id, "plan_changed", f"{task.id}/{plan['version']}", "approved", "План подтверждён.")
    await conn.execute("""
        UPDATE qa.tasks SET status = 'generating', step = 'research', version = version + 1,
               updated_at = clock_timestamp() WHERE id = %s
    """, (task.id,))
    await event(conn, user, task.id, "task_changed", task.id, "generating", "Начато исследование.")


async def retry(conn, user, task):
    if await one(conn, """
        SELECT 1 FROM qa.model_calls WHERE task_id = %s AND state = 'unknown' AND reconciled_at IS NULL LIMIT 1
    """, (task.id,)):
        raise Error("outcome_unknown")
    plan = task.plan_version and await one(conn, """
        SELECT status FROM qa.plans WHERE task_id = %s AND version = %s
    """, (task.id, task.plan_version))
    if plan and plan["status"] == "approved" and task.step not in (None, "plan"):
        rejected = task.test_id and await one(conn, """
            SELECT 1 FROM qa.tests WHERE id = %s AND status = 'rejected'
        """, (task.test_id,))
        await conn.execute("""
            UPDATE qa.tasks SET status = 'generating', reason = NULL, version = version + 1,
                   step = CASE WHEN %s THEN 'research' ELSE step END,
                   test_id = CASE WHEN %s THEN NULL ELSE test_id END,
                   updated_at = clock_timestamp() WHERE id = %s
        """, (bool(rejected), bool(rejected), task.id))
        detail = "Тест отклонён, повтор начинается с исследования." if rejected else "Повтор шага с подтверждённым планом."
        await event(conn, user, task.id, "task_changed", task.id, "generating", detail)
        return
    await supersede(conn, user, task, "Повтор составления плана.")
    await conn.execute("""
        UPDATE qa.tasks SET status = 'planning', step = 'plan', reason = NULL, question = NULL, plan_version = NULL,
               test_id = NULL, version = version + 1, updated_at = clock_timestamp() WHERE id = %s
    """, (task.id,))
    await event(conn, user, task.id, "task_changed", task.id, "planning", "Повтор составления плана.")


async def reconcile(conn, user, task):
    wait = (await one(conn, "SELECT qa.reconcile_call(%s) AS wait", (task.id,)))["wait"]
    if wait:
        raise Error("call_in_progress", wait)
    if wait is None and task.reason != "outcome_unknown":
        raise Error("decision_not_allowed")
    await conn.execute("""
        UPDATE qa.tasks SET reason = 'outcome_reconciled', version = version + 1, updated_at = clock_timestamp()
        WHERE id = %s
    """, (task.id,))
    await event(conn, user, task.id, "task_changed", task.id, "failed",
                "Сверка: ожидание обращения закончено, исход не установлен, резерв учтён полностью.")


async def cancel_task(conn, task, reason, user=None):
    task_id = task.id
    await conn.execute("""
        INSERT INTO qa.cancellations (task_id, actor, reason) VALUES (%s, %s, %s)
    """, (task_id, Jsonb(user.actor.model_dump()) if user else None, reason))
    await event(conn, user, task_id, "cancel_requested", task_id, task.status, reason)
    await finish_cancel(conn, task, reason, user, 2)


async def finish_cancel(conn, task, reason, user=None, increment=1):
    task_id = task.id
    plan = await one(conn, """
        UPDATE qa.plans SET status = 'superseded'
        WHERE task_id = %s AND version = %s AND status IN ('proposed', 'approved') RETURNING version
    """, (task_id, task.plan_version))
    if plan:
        await event(conn, user, task_id, "plan_changed", f"{task_id}/{task.plan_version}", "superseded", "Задача отменена.")
    await conn.execute("""
        UPDATE qa.tasks SET version = version + %s, status = 'cancelled', reason = %s,
               updated_at = clock_timestamp(), step = NULL, question = NULL WHERE id = %s
    """, (increment, reason, task_id))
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


PUBLICATION_LOCK = "SELECT pg_advisory_xact_lock(hashtext('qa.publications'), hashtext(%s))"
ACTIVE = "SELECT 1 FROM qa.publications WHERE file_sha256 = %s AND status IN ('requested', 'unknown', 'opened')"
RETRYABLE = ("github_rejected", "not_created", "branch_conflict")


async def confirm_publication(conn, user, run_id, body):
    run = await queries.run(conn, run_id)
    await conn.execute(PUBLICATION_LOCK, (run.file_sha256,))
    task = await queries.task(conn, run.task_id)
    if task.author.id != user.actor.id:
        raise Error("forbidden_not_owner")
    check_version(run, body)
    await queries.publishable(conn, run_id)
    preview = await queries.current_preview(conn, run_id)
    if preview["status"] != "ready":
        raise Error("decision_not_allowed")
    if (body.base_sha, body.file_sha256, body.diff_sha256) != (
            preview["base_sha"], preview["file_sha256"], preview["diff_sha256"]):
        raise Error("version_mismatch")
    if await one(conn, ACTIVE, (run.file_sha256,)):
        raise Error("decision_not_allowed")
    publication_id = "pub_" + uuid4().hex
    await conn.execute("""
        INSERT INTO qa.publications (id, task_id, run_id, preview_id, file_sha256, initiator_id, initiator_name,
                                     suspension_seq, branch)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
    """, (publication_id, run.task_id, run_id, preview["id"], run.file_sha256, user.actor.id,
          user.actor.display_name, user.suspension_seq, "qa/" + publication_id))
    await event(conn, user, run.task_id, "publication_changed", publication_id, "requested", "Публикация подтверждена.")
    return await queries.publication(conn, publication_id)


async def retry_publication(conn, user, publication_id, body):
    publication = await queries.publication(conn, publication_id)
    await conn.execute(PUBLICATION_LOCK, (publication.preview.file_sha256,))
    row = await one(conn, """
        SELECT b.version, b.status, b.reason, b.suspension_seq,
               (SELECT w.id FROM qa.previews w JOIN qa.catalog c ON c.catalog_sha = w.base_sha
                WHERE w.run_id = b.run_id) = b.preview_id AS current
        FROM qa.publications b WHERE b.id = %s FOR UPDATE
    """, (publication_id,))
    task = await queries.task(conn, publication.task_id)
    if task.author.id != user.actor.id:
        raise Error("forbidden_not_owner")
    if row["version"] != body.expected_version:
        raise Error("version_mismatch")
    if row["status"] == "unknown":
        raise Error("outcome_unknown")
    if row["status"] != "failed" or row["reason"] not in RETRYABLE or row["suspension_seq"] != user.suspension_seq:
        raise Error("decision_not_allowed")
    if not row["current"]:
        raise Error("version_mismatch")
    await queries.publishable(conn, publication.run_id)
    if await one(conn, ACTIVE, (publication.preview.file_sha256,)):
        raise Error("decision_not_allowed")
    await conn.execute("""
        UPDATE qa.publications SET status = 'requested', reason = NULL, version = version + 1 WHERE id = %s
    """, (publication_id,))
    await event(conn, user, publication.task_id, "publication_changed", publication_id, "requested",
                "Публикация повторена.")
    return await queries.publication(conn, publication_id)
