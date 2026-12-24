import contextlib
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row, tuple_row
from psycopg.types.json import Jsonb

from . import agent, attempt, checks, protocol, queue, registry, research, results, sandbox, steps
from .catalog import SCENARIOS
from .checks import Blocked

UNAVAILABLE = (psycopg.errors.QueryCanceled, psycopg.errors.InsufficientPrivilege, psycopg.errors.LockNotAvailable)
RESEARCH_TRIES = 3
CLARIFY_WAIT = research.TIME_LIMIT
MEASURE_INTERVAL = 30


@contextmanager
def exclusive(conn):
    if not conn.execute("SELECT pg_try_advisory_lock(hashtext('qa.browser'))").fetchone()[0]:
        raise Blocked("исполнитель уже работает")
    try:
        yield
    finally:
        if not conn.closed:
            conn.execute("SELECT pg_advisory_unlock(hashtext('qa.browser'))")


def execute(conn, work):
    users = 1 if work.generated else max(SCENARIOS[work.scenario].users)
    return attempt.run_attempt(
        conn, target=work.target, test_sha=work.test_sha, scenario_id=work.scenario,
        user_count=users, lease=work.lease, generated=work.generated,
    )[0]


def measure(conn):
    try:
        attempt.measure_unconfirmed(conn)
    except Exception as error:
        print(f"Среды не измерены: {type(error).__name__}", file=sys.stderr)


def note(conn, task_id, detail):
    status = research.scalar(conn, "SELECT status FROM qa.tasks WHERE id = %s FOR UPDATE", (task_id,))
    conn.execute("SELECT qa.append_event(%s, 'task_changed', %s, %s, NULL, %s)", (task_id, task_id, status, detail))


def claim_research(conn, skip_stage=False):
    if checks.TEST_AUTHOR == "agents":
        item = steps.claim(conn, skip_stage)
        return item and (item, None)
    found = research.one(conn, """
        SELECT p.id, p.task_id, p.operations FROM qa.proposals p JOIN qa.tasks t ON t.id = p.task_id
        JOIN qa.plans l ON l.task_id = t.id AND l.version = t.plan_version
        WHERE t.kind = 'text' AND t.status = 'generating' AND t.step = 'research' AND p.plan_version = t.plan_version
          AND NOT (%s AND l.target->>'environment' = 'stage')
          AND NOT EXISTS (SELECT FROM qa.cancellations c WHERE c.task_id = t.id)
          AND p.id = (SELECT max(q.id) FROM qa.proposals q WHERE q.task_id = t.id AND q.plan_version = t.plan_version)
          AND NOT EXISTS (SELECT FROM qa.researches r WHERE r.task_id = t.id AND r.status IN ('waiting', 'running'))
          AND NOT EXISTS (SELECT FROM qa.researches r WHERE r.proposal_id = p.id
                          AND (r.status <> 'finished' OR r.outcome <> 'interrupted'))
          AND NOT EXISTS (SELECT FROM qa.researches r WHERE r.task_id = t.id AND r.plan_version = t.plan_version
                          AND r.status = 'finished' AND r.handled_at IS NULL
                          AND NOT EXISTS (SELECT FROM qa.tests x WHERE x.research_id = r.id))
          AND (SELECT count(*) FROM qa.researches r WHERE r.proposal_id = p.id) < %s
        ORDER BY p.created_at, p.id LIMIT 1
    """, (skip_stage, RESEARCH_TRIES))
    if not found:
        return None
    try:
        item = research.begin(conn, found["task_id"], found["id"])
    except Blocked as error:
        print(f"Исследование {found['task_id']} не начато: {error}", file=sys.stderr)
        return None
    with conn.transaction():
        note(conn, item.task_id, "Исследование ожидает доступ к stage." if item.request is not None
             else "Исследование ожидает браузер.")
    return item, found["operations"]


def clarifier(conn, item):
    def clarify(info):
        request = {key: info[key] for key in ("index", "operation", "reason", "candidates", "elements", "number")}
        if protocol.LOGIN.search(json.dumps(request, ensure_ascii=False)):
            return None
        with conn.transaction():
            if not item.lock(conn):
                raise research.Lost
            saved = research.one(conn, """
                SELECT c.research_id, c.number, c.operations, c.call_id FROM qa.clarifications c
                JOIN qa.researches r ON r.id = c.research_id JOIN qa.proposals p ON p.id = r.proposal_id
                JOIN qa.researches n ON n.id = %s JOIN qa.proposals q ON q.id = n.proposal_id
                WHERE r.task_id = n.task_id AND r.plan_version = n.plan_version AND c.status = 'answered'
                  AND c.source_research IS NULL AND c.request = %s
                  AND coalesce(p.source_id, p.id) = coalesce(q.source_id, q.id)
                ORDER BY c.answered_at, c.research_id LIMIT 1
            """, (item.id, Jsonb(request)))
            if saved:
                conn.execute("""
                    INSERT INTO qa.clarifications (research_id, number, request, status, operations, call_id,
                                                   answered_at, source_research, source_number)
                    VALUES (%s, %s, %s, 'answered', %s, %s, clock_timestamp(), %s, %s)
                """, (item.id, info["number"], Jsonb(request), Jsonb(saved["operations"]), saved["call_id"],
                      saved["research_id"], saved["number"]))
                note(conn, item.task_id, f"Элемент не определён: {info['reason']}. Использовано сохранённое уточнение "
                                         f"{info['number']} без нового обращения.")
                return saved["operations"]
            conn.execute("""
                INSERT INTO qa.clarifications (research_id, number, request) VALUES (%s, %s, %s)
            """, (item.id, info["number"], Jsonb(request)))
            note(conn, item.task_id, f"Элемент не определён: {info['reason']}. Запрошено уточнение {info['number']}.")
        deadline = time.monotonic() + CLARIFY_WAIT
        while time.monotonic() < deadline:
            if sandbox.stop.is_set():
                raise research.Finished("interrupted", "исследование прервано")
            try:
                research.renew(conn, item)
            except psycopg.Error:
                raise research.Lost from None
            row = research.one(conn, """
                SELECT status, operations FROM qa.clarifications WHERE research_id = %s AND number = %s
            """, (item.id, info["number"]))
            if row["status"] == "answered":
                return row["operations"]
            if row["status"] != "pending":
                return None
            sandbox.stop.wait(research.POLL)
        return None
    return clarify


def explore(conn, item, operations):
    if isinstance(item, agent.AgentRun):
        return agent.execute(conn, item)
    if isinstance(item, steps.Check):
        return steps.verify(conn, item)
    with conn.transaction():
        note(conn, item.task_id, "Начато исследование в браузере.")
    return research.execute(conn, item, operations, clarifier(conn, item))


def explored(conn, item, future):
    try:
        done = future.result()
    except Exception as error:
        print(f"Ошибка шага задачи {item.task_id}: {type(error).__name__}", file=sys.stderr)
        return
    if isinstance(item, research.Research) and done["written"]:
        detail = f"Исследование завершено: {done['outcome'] or done['status']}."
        if done["reasons"]:
            detail += " " + " ".join(done["reasons"])
        try:
            with conn.transaction():
                note(conn, item.task_id, detail[:2000])
        except psycopg.errors.DeadlockDetected:
            print(f"Событие исследования {item.task_id} не записано.", file=sys.stderr)


def abandon(conn, item, reason=None):
    with contextlib.suppress(psycopg.Error):
        if isinstance(item, agent.AgentRun):
            agent.finish(conn, item, "interrupted", reason or "исполнитель остановлен до получения stage", {})
        elif reason:
            research.finish(conn, item, "cancelled", None, [reason], None, True)
        else:
            research.finish(conn, item, "finished", "interrupted", ["исполнитель остановлен до получения stage"], None)
    if item.request is not None:
        with contextlib.suppress(psycopg.Error):
            conn.execute("SELECT environments.release_research(%s)", (item.request,))


def keep_waiting(conn, waiting, take):
    item, _ = waiting
    if isinstance(item, steps.Check):
        return True
    try:
        return (agent.renew if isinstance(item, agent.AgentRun) else research.poll_stage)(conn, item, take)
    except (research.Cancelled, research.Finished) as error:
        abandon(conn, item, str(error))
    except research.Lost:
        abandon(conn, item)
    return None


def recover(conn, browser, shutdown):
    while not shutdown.is_set():
        try:
            queue.check_pending(conn)
            if attempt.recover(browser) or research.recover(browser) or agent.recover(browser):
                raise Blocked("не удалось очистить ресурсы исполнителя")
            queue.check_pending(conn, recovering=True)
            results.maintain(conn, attempt.ATTEMPTS)
            return
        except UNAVAILABLE:
            print("Реестр недоступен. Повтор восстановления через секунду.", file=sys.stderr)
            shutdown.wait(1)


def complete(conn, browser, work, future, shutdown):
    data = future.result()
    if data["cleanup_errors"]:
        attempt_id = work.lease.attempt_id
        errors = sandbox.cleanup(attempt_id)
        errors.extend(registry.revoke_users(browser, attempt.ATTEMPTS / attempt_id / "users.json"))
        if errors:
            raise Blocked("не удалось очистить ресурсы попытки")
    try:
        return queue.complete(conn, work, data, stopping=shutdown.is_set())
    except queue.LostLease:
        if not queue.cancel_cleaned(conn, work):
            raise Blocked("аренда потеряна, требуется восстановление") from None
        return None


def process(conn, browser, shutdown, pool):
    work = future = waiting = exploring = measuring = None
    next_check = next_heartbeat = next_measure = 0
    while future or exploring or not shutdown.is_set():
        now = time.monotonic()
        try:
            if now >= next_check:
                queue.check_pending(conn)
                research.recover(conn)
                agent.recover(conn)
                next_check = now + 5
            if now >= next_heartbeat:
                conn.execute("UPDATE qa.runner SET heartbeat = clock_timestamp()")
                results.maintain(conn, attempt.ATTEMPTS)
                next_heartbeat = now + 1
            if future:
                if not queue.renew(conn, work) or shutdown.is_set():
                    sandbox.stop.set()
                if future.done():
                    work = complete(conn, browser, work, future, shutdown)
                    future = None
            if exploring:
                if shutdown.is_set():
                    sandbox.stop.set()
                if exploring[1].done():
                    explored(conn, *exploring)
                    exploring = None
            if measuring and measuring.done():
                measuring = None
            if waiting:
                if shutdown.is_set():
                    abandon(conn, waiting[0])
                    waiting = None
                else:
                    free = not (future or exploring or measuring or work)
                    ready = keep_waiting(conn, waiting, free)
                    if ready is None:
                        waiting = None
                    elif ready and free:
                        sandbox.stop.clear()
                        exploring = (waiting[0], pool.submit(explore, browser, *waiting))
                        waiting = None
            if not future and not exploring and not measuring and not shutdown.is_set():
                if not work:
                    work = queue.claim(conn)
                if work:
                    sandbox.stop.clear()
                    if shutdown.is_set():
                        break
                    future = pool.submit(execute, browser, work)
                elif found := claim_research(conn, skip_stage=bool(waiting)):
                    if found[0].request is not None:
                        waiting = found
                        continue
                    if keep_waiting(conn, found, True):
                        sandbox.stop.clear()
                        exploring = (found[0], pool.submit(explore, browser, *found))
                elif now >= next_measure:
                    measuring = pool.submit(measure, browser)
                    next_measure = now + MEASURE_INTERVAL
        except UNAVAILABLE:
            sandbox.stop.set()
            if shutdown.is_set():
                raise
            print("Проверка доступа недоступна. Ожидание восстановления.", file=sys.stderr)
            next_check = 0
            shutdown.wait(1)
            continue
        delay = max(0, next_check - time.monotonic())
        if future and not future.done():
            time.sleep(min(delay, 0.25))
        elif not future:
            shutdown.wait(min(delay, 0.5))


def serve(conn, browser, shutdown: threading.Event, *, recover_only=False):
    with exclusive(conn):
        conn.row_factory = dict_row
        conn.execute("SET statement_timeout = '2s'")
        conn.execute("SET idle_in_transaction_session_timeout = '15s'")
        try:
            recover(conn, browser, shutdown)
            if recover_only or shutdown.is_set():
                return
            conn.execute("SET idle_session_timeout = '15s'")
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    process(conn, browser, shutdown, pool)
                finally:
                    sandbox.stop.set()
            queue.check_pending(conn, recovering=True)
        finally:
            if not conn.closed:
                conn.execute("UPDATE qa.runner SET heartbeat = NULL")
            conn.row_factory = tuple_row
