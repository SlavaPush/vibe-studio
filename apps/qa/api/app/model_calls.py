import asyncio
import json
import re
from contextlib import suppress

import httpx
from psycopg.pq import TransactionStatus

from apps.qa.runner import protocol
from app import actions, providers, queries
from app.db import access_timeout, many, one
from app.errors import Error

POLL_SECONDS = 1
RETRY = ("invalid_response", "addition_rejected", "refusal")
REJECTED = ("authorization", "request_rejected", "overloaded", "rate_limited")
DETAIL_LIMIT = 300
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


def masked(message):
    text = " ".join(CONTROL.sub(" ", message).split())
    return queries.REDACTED if queries.unsafe(text) or EMAIL.search(text) or protocol.LOGIN.search(text) else text


def rejection(code, message):
    if not message:
        return None
    text = masked(f"{code}: {message}")
    if text == queries.REDACTED:
        return f"{code}: {queries.REDACTED}"
    return text if len(text) <= DETAIL_LIMIT else text[:DETAIL_LIMIT - 1] + "…"


async def check_access(conn, task):
    if task.cancel or task.status == "cancelled":
        return False
    async with access_timeout():
        row = await one(conn, """
            SELECT s.state, s.is_test, s.suspension_seq = t.suspension_seq AS current
            FROM qa.tasks t JOIN qa.profiles p ON p.id = t.author_id
            LEFT JOIN LATERAL access.account_status(p.account_id) s ON true WHERE t.id = %s
        """, (task.id,))
    if row["state"] == "active" and row["current"] and not row["is_test"]:
        return True
    if task.status != "ready":
        reason = "access_suspended" if row["state"] in ("active", "suspended") else "access_revoked"
        await actions.cancel_task(conn, task, reason)
    return False


async def fail(conn, task, reason):
    if task.status in ("planning", "generating") and not task.cancel:
        await conn.execute("""
            UPDATE qa.tasks SET version = version + 1, status = 'failed', reason = %s,
                   updated_at = clock_timestamp() WHERE id = %s
        """, (reason, task.id))
        await actions.event(conn, None, task.id, "task_changed", task.id, "failed", reason)


async def finish(conn, call_id, result, state):
    return await one(conn, """
        UPDATE qa.model_calls SET state = %s, finished_at = clock_timestamp(), reason = %s, detail = %s,
               request_id = %s, input_tokens = %s, cached_tokens = %s, output_tokens = %s
        WHERE id = %s AND state IN ('reserved', 'sent') RETURNING *
    """, (state, result.reason, rejection(result.reason, result.detail), result.request_id, result.input_tokens,
          result.cached_tokens, result.output_tokens, call_id))


async def recover_calls(conn, task_id=None):
    pending = await many(conn, """
        SELECT id, task_id, task_version FROM qa.model_calls
        WHERE state IN ('reserved','sent') AND (%s::text IS NULL OR task_id = %s)
        ORDER BY task_id, id
    """, (task_id, task_id))
    for call in pending:
        async with conn.transaction():
            locked = await one(conn, "SELECT pg_try_advisory_xact_lock(-%s::bigint) AS free", (call["id"],))
            if not locked["free"]:
                continue
            task = await queries.task(conn, call["task_id"], lock=True)
            if await finish(conn, call["id"], providers.Result("outcome_unknown"), "unknown"):
                if task.version == call["task_version"] and await check_access(conn, task):
                    await fail(conn, task, "outcome_unknown")
    unresolved = await many(conn, """
        SELECT t.id FROM qa.tasks t JOIN qa.model_calls m ON m.task_id = t.id
        WHERE m.state = 'unknown' AND m.reconciled_at IS NULL AND t.status = 'failed'
          AND t.reason <> 'outcome_unknown' AND (%s::text IS NULL OR t.id = %s)
        ORDER BY t.id
    """, (task_id, task_id))
    for row in unresolved:
        async with conn.transaction():
            task = await queries.task(conn, row["id"], lock=True)
            if task.status == "failed" and task.reason not in ("outcome_unknown", "outcome_reconciled") and not task.cancel:
                await conn.execute("""
                    UPDATE qa.tasks SET version = version + 1, reason = 'outcome_unknown', updated_at = clock_timestamp()
                    WHERE id = %s
                """, (task.id,))
                await actions.event(conn, None, task.id, "task_changed", task.id, "failed", "outcome_unknown")


class Expired(Exception):
    pass


async def allowed(conn, task, guard):
    return guard is None or await guard(conn, task)


async def reserve(conn, task_id, participant_id, purpose, model, body, max_tokens, transport, version, guard=None):
    try:
        return await reserve_once(conn, task_id, participant_id, purpose, model, body, max_tokens, transport,
                                  version, guard)
    except Expired:
        return None


async def reserve_once(conn, task_id, participant_id, purpose, model, body, max_tokens, transport, version, guard):
    reserved_input = len(json.dumps(body, ensure_ascii=False, allow_nan=False).encode()) + 1024
    async with conn.transaction():
        task = await queries.task(conn, task_id, lock=True)
        if task.author.id != participant_id:
            raise Error("forbidden_not_owner")
        if task.kind != "text" or task.mode == "none" or (version is not None and task.version != version):
            raise Error("decision_not_allowed")
        if not await allowed(conn, task, guard) or not await check_access(conn, task):
            return None
        await actions.check_paid(conn)
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('qa.model_calls'))")
        limits = await one(conn, """
            WITH usage AS (
                SELECT task_id = %s AS same_task, participant_id, purpose,
                       created_at >= date_trunc('day', statement_timestamp(), 'UTC') AS today,
                       state IN ('reserved', 'sent') AS pending, state = 'unknown' AND reconciled_at IS NULL AS unresolved,
                       coalesce(input_tokens, reserved_input)::bigint + coalesce(output_tokens, reserved_output) AS tokens
                FROM qa.model_calls WHERE state <> 'cancelled'
                  AND (task_id = %s OR created_at >= date_trunc('day', statement_timestamp(), 'UTC'))
            )
            SELECT l.calls_per_task - count(*) FILTER (WHERE same_task) AS calls,
                   bool_or(pending AND same_task) AS pending,
                   bool_or(unresolved AND same_task) AS unresolved,
                   bool_or(purpose = 'explain' AND same_task) AS explained,
                   least(l.task_tokens - coalesce(sum(tokens) FILTER (WHERE same_task), 0),
                         l.participant_tokens - coalesce(sum(tokens) FILTER (WHERE today AND participant_id = %s), 0),
                         l.total_tokens - coalesce(sum(tokens) FILTER (WHERE today), 0)) AS remaining
            FROM qa.model_limits l LEFT JOIN usage ON true
            GROUP BY l.calls_per_task, l.task_tokens, l.participant_tokens, l.total_tokens
        """, (task_id, task_id, participant_id))
        if limits["unresolved"]:
            raise Error("outcome_unknown")
        if purpose == "explain":
            if task.status != "ready" or limits["explained"]:
                raise Error("decision_not_allowed")
        elif task.status not in ("planning", "generating") or task.step != purpose:
            raise Error("decision_not_allowed")
        if limits["calls"] <= 0 or limits["remaining"] < reserved_input + max_tokens:
            raise Error("model_limit")
        if limits["pending"]:
            raise Error("decision_not_allowed")
        if task.mode == "mock" and not isinstance(transport, httpx.MockTransport):
            raise Error("model_configuration")
        key = model.key(task.mode == "mock")
        call = await one(conn, """
            INSERT INTO qa.model_calls (task_id, task_version, participant_id, purpose, provider, model,
                                        price_version, input_price, cached_price, output_price, reserved_input, reserved_output)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, client_id
        """, (task_id, task.version, participant_id, purpose, model.provider, model.name, providers.PRICE_VERSION,
              model.input_price, model.cached_price, model.output_price, reserved_input, max_tokens))
        if not await allowed(conn, task, guard):
            raise Expired
        await conn.execute("SELECT pg_advisory_lock(-%s::bigint)", (call["id"],))
        return call["id"], call["client_id"], task.version, key


async def before_send(conn, task_id, version, call_id, guard=None):
    try:
        async with conn.transaction():
            task = await queries.task(conn, task_id, lock=True)
            if task.version != version or not await allowed(conn, task, guard) or not await check_access(conn, task):
                await finish(conn, call_id, providers.Result("decision_not_allowed"), "cancelled")
                return False
            await actions.check_paid(conn)
            sent = await conn.execute("""
                UPDATE qa.model_calls SET state = 'sent' WHERE id = %s AND state = 'reserved'
            """, (call_id,))
            if sent.rowcount == 1 and not await allowed(conn, task, guard):
                raise Expired
            return sent.rowcount == 1
    except Expired:
        await finish(conn, call_id, providers.Result("decision_not_allowed"), "cancelled")
        return False
    except Error as exc:
        await finish(conn, call_id, providers.Result(exc.code), "cancelled")
        raise


async def wait_response(conn, task_id, version, request):
    pending = asyncio.create_task(request)
    try:
        async with asyncio.timeout(providers.TIMEOUT):
            while not pending.done():
                done, _ = await asyncio.wait([pending], timeout=POLL_SECONDS)
                if not done:
                    async with conn.transaction():
                        task = await queries.task(conn, task_id, lock=True)
                        if task.version != version or not await check_access(conn, task):
                            return None
            return pending.result()
    except (TimeoutError, httpx.HTTPError, OSError):
        return None
    finally:
        if not pending.done():
            pending.cancel()
            with suppress(asyncio.CancelledError):
                await pending


async def settle(conn, task_id, version, call_id, result, state, error, final, guard, apply):
    async with conn.transaction():
        task = await queries.task(conn, task_id, lock=True)
        record = await finish(conn, call_id, result, state)
        current = (record and task.version == version and await allowed(conn, task, guard)
                   and await check_access(conn, task))
        if current and error and final:
            await fail(conn, task, error)
        if current and not error and apply:
            await apply(conn, task, result.answer, record)
        return record, current


async def call_model(conn, purpose, task_id, participant_id, prompt, schema, max_tokens, *,
                     data, validate=None, transport=None, version=None, guard=None, apply=None):
    if not conn.autocommit or conn.info.transaction_status != TransactionStatus.IDLE:
        raise Error("model_configuration")
    if purpose not in ("plan", "research", "verify", "explain") or type(max_tokens) is not int or max_tokens <= 0:
        raise Error("validation_error")
    validator = providers.validator(schema)
    await recover_calls(conn, task_id)
    model, correction = providers.PRIMARY, None
    while True:
        body = providers.payload(model, prompt, data, schema, max_tokens, correction)
        reservation = await reserve(conn, task_id, participant_id, purpose, model, body, max_tokens, transport,
                                    version, guard)
        if not reservation:
            raise Error("decision_not_allowed")
        call_id, client_id, version, key = reservation
        try:
            if not await before_send(conn, task_id, version, call_id, guard):
                raise Error("decision_not_allowed")
            response = await wait_response(conn, task_id, version, providers.send(model, key, client_id, body, transport))
            result = (providers.parse(response, model.provider, key, validator, validate)
                      if response is not None else providers.Result("outcome_unknown"))
            reason = result.reason
            retry = purpose != "explain" and not correction and reason in RETRY
            fallback = purpose != "explain" and not correction and reason in REJECTED and model != providers.FALLBACK
            error = "invalid_response" if reason in RETRY else "model_unavailable" if reason in REJECTED else reason
            state = "ok" if not reason else "unknown" if reason == "outcome_unknown" else "failed"
            final = not (retry or fallback)
            try:
                record, current = await settle(conn, task_id, version, call_id, result, state, error, final, guard, apply)
            except Exception:
                if conn.closed or conn.broken or not apply or error:
                    raise
                await settle(conn, task_id, version, call_id, result, state, "result_not_saved", True, guard, None)
                raise Error("result_not_saved") from None
            if not current:
                raise Error("decision_not_allowed")
            if retry:
                correction = rejection(reason, result.detail) or reason
            elif fallback:
                model = providers.FALLBACK
            elif error:
                raise Error(error)
            else:
                return result.answer, record
        finally:
            if not conn.closed:
                await conn.execute("SELECT pg_advisory_unlock(-%s::bigint)", (call_id,))
