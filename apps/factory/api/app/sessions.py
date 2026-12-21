import hashlib
import hmac
import ipaddress
import logging
import math
import secrets
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import psycopg
from fastapi import Request

from app import passwords
from app.config import Settings
from app.db import Database, from_text, to_text, utcnow
from app.errors import ErrorCode, FactoryError, rate_limited
from app.registry import access_unavailable
from app.schemas import FactorySessionRequest, Participant, Role
from app.tasks import new_id

WINDOW = 15 * 60
SOURCE_LIMIT = 30
PAIR_LIMIT = 5
STATUS_TTL = 5.0
PASSWORD_SLOTS = 2
PASSWORD_WAIT = 5.0
DUMMY_HASH = passwords.hash_password(secrets.token_urlsafe(32))
DB_ERRORS = (sqlite3.Error, psycopg.Error)
SESSION_SQL = (
    "SELECT p.id, p.display_name, p.role, s.account_id, s.access_version, s.expires_at FROM sessions s "
    "JOIN participants p ON p.id = s.participant_id AND p.account_id = s.account_id "
    "WHERE s.token_hash = :hash AND s.expires_at > :now"
)
PROFILE_SQL = (
    "INSERT INTO participants (id, display_name, role, created_at, account_id) "
    "VALUES (:id, :name, :role, :now, :account) "
    "ON CONFLICT (account_id) DO UPDATE SET display_name = excluded.display_name "
    "RETURNING id, display_name"
)

logger = logging.getLogger("factory.sessions")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def unauthorized() -> FactoryError:
    return FactoryError(401, ErrorCode.unauthorized, "Сеанс не найден или истёк. Войдите по логину и паролю.")


def invalid_credentials() -> FactoryError:
    return FactoryError(401, ErrorCode.invalid_credentials, "Неверный логин или пароль.")


def client_address(request: Request, settings: Settings) -> str:
    peer = request.client.host if request.client else "unknown"
    if not settings.trust_proxy_headers:
        return peer
    if settings.client_ip_source in ("xff_from_end", "xff_first"):
        chain = [item.strip() for value in request.headers.getlist("x-forwarded-for") for item in value.split(",")]
        if settings.client_ip_source == "xff_first":
            value = chain[0] if chain else ""
        else:
            value = chain[-settings.proxy_hops] if len(chain) >= settings.proxy_hops else ""
    else:
        value = request.headers.get(settings.client_ip_source, "").strip()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return peer


@dataclass
class Counter:
    pending: int = 0
    failures: deque[float] = field(default_factory=deque)

    def check(self, limit: int, now: float) -> None:
        while self.failures and self.failures[0] <= now - WINDOW:
            self.failures.popleft()
        if len(self.failures) + self.pending >= limit:
            retry = math.ceil(self.failures[0] + WINDOW - now) if self.failures else 1
            raise rate_limited("Слишком много попыток входа. Повторите позже.", retry)


class LoginLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.secret = secrets.token_bytes(32)
        self.counters: dict[bytes, Counter] = {}
        self.lock = threading.Lock()
        self.cleanup_at = clock() + WINDOW

    def key(self, *parts: str) -> bytes:
        return hmac.digest(self.secret, "\n".join(parts).encode("utf-8"), "sha256")

    @contextmanager
    def attempt(self, source: str, login: str) -> Iterator[None]:
        source_key = self.key("source", source)
        pair_key = self.key("pair", source, login.strip().lower())
        with self.lock:
            now = self.clock()
            if now >= self.cleanup_at:
                self.counters = {
                    key: counter for key, counter in self.counters.items()
                    if counter.pending or (counter.failures and counter.failures[-1] > now - WINDOW)
                }
                self.cleanup_at = now + WINDOW
            by_source = self.counters.setdefault(source_key, Counter())
            by_source.check(SOURCE_LIMIT, now)
            pair = self.counters.setdefault(pair_key, Counter())
            pair.check(PAIR_LIMIT, now)
            by_source.pending += 1
            pair.pending += 1
        outcome = None
        try:
            yield
            outcome = "ok"
        except FactoryError as error:
            outcome = error.code
            raise
        finally:
            with self.lock:
                by_source.pending -= 1
                pair.pending -= 1
                if outcome == ErrorCode.invalid_credentials:
                    now = self.clock()
                    by_source.failures.append(now)
                    pair.failures.append(now)
                elif outcome == "ok":
                    pair.failures.clear()
                for key, counter in ((source_key, by_source), (pair_key, pair)):
                    if not counter.pending and not counter.failures:
                        self.counters.pop(key, None)


@dataclass(frozen=True)
class Session:
    participant: Participant
    suspension_seq: int
    account_id: str


class StreamGuard:
    def __init__(self, sessions: "SessionStore", token: str | None) -> None:
        self.sessions = sessions
        self.token = token
        self.closed = False

    def _check(self, fresh: bool) -> bool:
        if self.closed:
            return False
        try:
            self.sessions.check(self.token, fresh=fresh)
        except FactoryError:
            return False
        except Exception:
            logger.exception("Проверка сеанса потока событий не выполнена")
            return False
        return True

    def ready(self) -> bool:
        return self._check(fresh=False)

    def recheck(self) -> bool:
        return self._check(fresh=True)


class SessionStore:
    def __init__(
        self, db: Database, settings: Settings, registry: Any, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.db = db
        self.settings = settings
        self.registry = registry
        self.clock = clock
        self.secure = settings.cookie_secure
        self.cookie = "__Host-factory_session" if self.secure else "factory_session"
        self.limiter = LoginLimiter(clock)
        self.password_slots = threading.BoundedSemaphore(PASSWORD_SLOTS)
        self._statuses: dict[str, tuple[float, int | None, int | None]] = {}
        self._lock = threading.Lock()

    def _store_status(self, account_id: str, started: float, version: int | None, seq: int | None) -> None:
        with self._lock:
            current = self._statuses.get(account_id)
            if current is None or current[0] <= started:
                self._statuses[account_id] = (started, version, seq)

    def remember(self, status: dict[str, Any], started: float) -> None:
        self._store_status(status["account_id"], started, status["access_version"], status["suspension_seq"])

    def cached_seq(self, account_id: str, access_version: int) -> int | None:
        with self._lock:
            entry = self._statuses.get(account_id)
        if entry is None or entry[1] != access_version or self.clock() - entry[0] >= STATUS_TTL:
            return None
        return entry[2]

    def _verify(self, password: str, stored: str) -> bool:
        if not self.password_slots.acquire(timeout=PASSWORD_WAIT):
            raise access_unavailable()
        try:
            return passwords.verify_password(password, stored)
        finally:
            self.password_slots.release()

    def login(
        self, request: FactorySessionRequest, source: str, current_token: str | None
    ) -> tuple[Participant, str]:
        with self.limiter.attempt(source, request.login):
            account = self.registry.lookup(passwords.normalize_login(request.login))
            valid = self._verify(request.password, account["password_hash"] if account else DUMMY_HASH)
            started = self.clock()
            if account is None:
                status = self.registry.finish(None, None, False)
            else:
                status = self.registry.finish(account["account_id"], account["access_version"], valid)
            if status is None or status["is_test"]:
                raise invalid_credentials()
            result = self._open(status, current_token)
            self.remember(status, started)
        return result

    def _open(self, status: dict[str, Any], current_token: str | None) -> tuple[Participant, str]:
        token = secrets.token_urlsafe(32)
        now = utcnow()
        expires_at = now + timedelta(hours=self.settings.session_ttl_hours)
        try:
            with self.db.transaction() as conn:
                if current_token:
                    conn.execute("DELETE FROM sessions WHERE token_hash = :hash", {"hash": token_hash(current_token)})
                profile = conn.fetchone(
                    PROFILE_SQL,
                    {
                        "id": new_id("prt"),
                        "name": status["display_name"],
                        "role": Role.admin.value,
                        "now": to_text(now),
                        "account": status["account_id"],
                    },
                )
                conn.execute(
                    "INSERT INTO sessions (token_hash, participant_id, created_at, expires_at, account_id, access_version) "
                    "VALUES (:hash, :participant, :now, :expires, :account, :version)",
                    {
                        "hash": token_hash(token),
                        "participant": profile["id"],
                        "now": to_text(now),
                        "expires": to_text(expires_at),
                        "account": status["account_id"],
                        "version": status["access_version"],
                    },
                )
        except DB_ERRORS as error:
            logger.warning("Сеанс фабрики не создан: %s", type(error).__name__)
            raise access_unavailable() from None
        participant = Participant(
            id=profile["id"], display_name=profile["display_name"], role=Role.admin, expires_at=expires_at
        )
        return participant, token

    def logout(self, token: str | None) -> None:
        if not token:
            return
        try:
            with self.db.transaction() as conn:
                row = conn.fetchone(
                    "DELETE FROM sessions WHERE token_hash = :hash RETURNING account_id", {"hash": token_hash(token)}
                )
        except DB_ERRORS as error:
            logger.warning("Сеанс фабрики не удалён: %s", type(error).__name__)
            raise access_unavailable() from None
        if row is None or not row["account_id"]:
            return
        try:
            self.registry.record_logout(row["account_id"])
        except FactoryError:
            logger.warning("Событие выхода не записано в реестр доступа")

    def check(self, token: str | None, *, fresh: bool = False) -> Session:
        if not token:
            raise unauthorized()
        try:
            with self.db.connection() as conn:
                row = conn.fetchone(SESSION_SQL, {"hash": token_hash(token), "now": to_text(utcnow())})
        except DB_ERRORS as error:
            logger.warning("Сеанс фабрики не прочитан: %s", type(error).__name__)
            raise access_unavailable() from None
        if row is None:
            raise unauthorized()
        account_id = row["account_id"]
        seq = None if fresh else self.cached_seq(account_id, row["access_version"])
        if seq is None:
            started = self.clock()
            status = self.registry.status(account_id)
            if status is None or status["state"] != "active" or status["is_test"]:
                self._store_status(account_id, started, None, None)
                raise unauthorized()
            self.remember(status, started)
            if status["access_version"] != row["access_version"]:
                raise unauthorized()
            seq = status["suspension_seq"]
        participant = Participant(
            id=row["id"], display_name=row["display_name"], role=row["role"], expires_at=from_text(row["expires_at"])
        )
        return Session(participant, seq, account_id)

    def guard(self, token: str | None) -> StreamGuard:
        return StreamGuard(self, token)
