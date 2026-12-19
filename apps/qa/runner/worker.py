import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row, tuple_row

from . import attempt, queue, registry, research, results, sandbox
from .catalog import SCENARIOS
from .checks import Blocked

UNAVAILABLE = (psycopg.errors.QueryCanceled, psycopg.errors.InsufficientPrivilege, psycopg.errors.LockNotAvailable)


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
    return attempt.run_attempt(
        conn, target=work.target, test_sha=work.test_sha, scenario_id=work.scenario,
        user_count=max(SCENARIOS[work.scenario].users), lease=work.lease,
    )[0]


def recover(conn, browser, shutdown):
    while not shutdown.is_set():
        try:
            queue.check_pending(conn)
            if attempt.recover(browser) or research.recover(browser):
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
    work = future = None
    next_check = next_heartbeat = 0
    while future or not shutdown.is_set():
        now = time.monotonic()
        try:
            if now >= next_check:
                queue.check_pending(conn)
                research.recover(conn)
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
            if not future and not shutdown.is_set():
                if not work:
                    work = queue.claim(conn)
                if work:
                    sandbox.stop.clear()
                    if shutdown.is_set():
                        break
                    future = pool.submit(execute, browser, work)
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
