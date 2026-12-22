import logging
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.errors import ErrorCode, FactoryError

ACCESS_TIMEOUT = 2.0
POOL_SIZE = 4
STATUS_COLUMNS = "account_id::text AS account_id, state, access_version, suspension_seq, is_test"
WORK_COLUMNS = "s.account_id::text AS account_id, s.state, s.access_version, s.suspension_seq, s.is_test"
WORK_SQL = (
    f"SELECT p.allowed AS paid_allowed, {WORK_COLUMNS} FROM access.paid_operations_allowed() AS p(allowed) "
    "LEFT JOIN access.account_status(%s::uuid) AS s ON true"
)
STATUSES_SQL = (
    f"SELECT a.id::text AS requested, {WORK_COLUMNS} FROM unnest(%s::uuid[]) AS a(id) "
    "LEFT JOIN LATERAL access.account_status(a.id) AS s ON true"
)

STAGE_REFUSALS = frozenset({"22023", "55006", "25000"})

logger = logging.getLogger("factory.registry")


class StageRefused(Exception):
    def __init__(self, sqlstate: str, message: str) -> None:
        super().__init__(f"{sqlstate}: {message}")
        self.sqlstate = sqlstate
        self.message = message


def access_unavailable() -> FactoryError:
    return FactoryError(
        503,
        ErrorCode.access_unavailable,
        "Проверка доступа временно недоступна. Повторите позже.",
        retryable=True,
    )


def limit_statements(conn: psycopg.Connection) -> None:
    conn.execute(f"SET statement_timeout = {int(ACCESS_TIMEOUT * 1000)}")
    conn.execute("SET default_transaction_isolation = 'read committed'")


class Registry:
    def __init__(self, url: str, timeout: float = ACCESS_TIMEOUT) -> None:
        self.timeout = timeout
        self._pool: ConnectionPool | None = None
        self._executor: ThreadPoolExecutor | None = None
        if not url:
            logger.error("FACTORY_REGISTRY_URL не задан: вход в фабрику невозможен")
            return
        if not url.startswith(("postgresql://", "postgres://")):
            raise ValueError("FACTORY_REGISTRY_URL: ожидается postgresql://")
        self._pool = ConnectionPool(
            url,
            min_size=1,
            max_size=POOL_SIZE,
            timeout=timeout,
            open=True,
            configure=limit_statements,
            check=ConnectionPool.check_connection,
            kwargs={"autocommit": True, "row_factory": dict_row, "connect_timeout": 2},
        )
        self._executor = ThreadPoolExecutor(max_workers=POOL_SIZE, thread_name_prefix="factory-registry")

    def _fetch(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        with self._pool.connection(timeout=self.timeout) as conn:
            return conn.execute(sql, params).fetchall()

    def _call(
        self, sql: str, params: tuple[Any, ...], refusals: frozenset[str] = frozenset()
    ) -> list[dict[str, Any]]:
        if self._pool is None or self._executor is None:
            raise access_unavailable()
        try:
            future = self._executor.submit(self._fetch, sql, params)
        except RuntimeError:
            raise access_unavailable() from None
        try:
            return future.result(timeout=self.timeout)
        except FutureTimeout:
            future.cancel()
            logger.warning("Реестр доступа не ответил за %s с", self.timeout)
        except (psycopg.Error, OSError) as error:
            sqlstate = getattr(error, "sqlstate", None)
            if sqlstate in refusals:
                raise StageRefused(sqlstate, str(getattr(error.diag, "message_primary", None) or sqlstate)) from None
            logger.warning("Обращение к реестру доступа не выполнено: %s", type(error).__name__)
        raise access_unavailable()

    def _one(
        self, sql: str, params: tuple[Any, ...], refusals: frozenset[str] = frozenset()
    ) -> dict[str, Any] | None:
        rows = self._call(sql, params, refusals)
        return rows[0] if rows else None

    def request_stage(self, kind: str, release_id: str, initiator: str) -> int:
        return self._one(
            "SELECT environments.request_factory_stage(%s, %s, %s) AS request_no", (kind, release_id, initiator),
            STAGE_REFUSALS,
        )["request_no"]

    def take_stage(self, request_no: int) -> bool:
        return self._one(
            "SELECT environments.take_factory_stage(%s) AS held", (request_no,), STAGE_REFUSALS
        )["held"] is True

    def release_stage(self, request_no: int) -> bool:
        return self._one(
            "SELECT environments.release_factory_stage(%s) AS released", (request_no,), STAGE_REFUSALS
        )["released"] is True

    def stage_queue(self) -> list[dict[str, Any]]:
        return self._call("SELECT request_no, kind, object_id, initiator, state FROM environments.stage_queue()", ())

    def register_stage(self, url: str, commit_sha: str, change: str, release_id: str) -> int:
        return self._one(
            "SELECT environments.register('stage', %s, %s, NULL, %s, %s) AS version_no",
            (url, commit_sha, change, release_id), STAGE_REFUSALS,
        )["version_no"]

    def current(self, environment: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT url, commit_sha FROM environments.current() WHERE environment = %s", (environment,)
        )

    def register_prod(self, url: str, commit_sha: str, change: str, release_id: str) -> int:
        return self._one(
            "SELECT environments.register('prod', %s, %s, NULL, %s, %s) AS version_no",
            (url, commit_sha, change, release_id), STAGE_REFUSALS,
        )["version_no"]

    def login_begin(self, source_hash: bytes, pair_hash: bytes) -> dict[str, Any]:
        return self._one(
            "SELECT attempt_id::text AS attempt_id, retry_after FROM access.login_begin(%s::bytea, %s::bytea)",
            (source_hash, pair_hash),
        )

    def login_end(self, attempt_id: str, outcome: str) -> None:
        self._call("SELECT access.login_end(%s::uuid, %s)", (attempt_id, outcome))

    def lookup(self, login: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT account_id::text AS account_id, password_hash, access_version FROM access.login_lookup(%s)",
            (login,),
        )

    def finish(self, account_id: str | None, access_version: int | None, password_ok: bool) -> dict[str, Any] | None:
        return self._one(
            f"SELECT {STATUS_COLUMNS}, display_name "
            "FROM access.login_finish(%s::uuid, %s::integer, %s::boolean)",
            (account_id, access_version, password_ok),
        )

    def session_open(
        self, token_hash: bytes, account_id: str, access_version: int, previous_hash: bytes | None
    ) -> datetime | None:
        return self._one(
            "SELECT access.session_open(%s::bytea, %s::uuid, %s::integer, %s::bytea) AS expires_at",
            (token_hash, account_id, access_version, previous_hash),
        )["expires_at"]

    def session_status(self, token_hash: bytes) -> dict[str, Any] | None:
        return self._one(
            f"SELECT {STATUS_COLUMNS}, display_name, session_version, expires_at FROM access.session_status(%s::bytea)",
            (token_hash,),
        )

    def session_close(self, token_hash: bytes) -> str | None:
        return self._one("SELECT access.session_close(%s::bytea)::text AS account_id", (token_hash,))["account_id"]

    def record_logout(self, account_id: str) -> None:
        self._call("SELECT access.record_logout(%s::uuid)", (account_id,))

    def paid_allowed(self) -> bool:
        return self._one("SELECT access.paid_operations_allowed() AS allowed", ())["allowed"] is True

    def work_status(self, account_id: str) -> tuple[bool, dict[str, Any] | None]:
        row = self._one(WORK_SQL, (account_id,))
        status = None if row["state"] is None else {key: row[key] for key in row if key != "paid_allowed"}
        return row["paid_allowed"] is True, status

    def statuses(self, account_ids: list[str]) -> dict[str, dict[str, Any] | None]:
        rows = self._call(STATUSES_SQL, (account_ids,))
        return {
            row["requested"]: None if row["state"] is None else {key: row[key] for key in row if key != "requested"}
            for row in rows
        }

    def close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
        if self._pool is not None:
            self._pool.close()
