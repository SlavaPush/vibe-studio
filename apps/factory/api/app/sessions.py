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
from datetime import UTC
from typing import Any

import psycopg
from fastapi import Request

from app import passwords
from app.config import Settings
from app.db import Database, to_text, utcnow
from app.errors import ErrorCode, FactoryError, rate_limited
from app.registry import access_unavailable
from app.schemas import FactorySessionRequest, Participant, Role
from app.tasks import new_id

WINDOW = 15 * 60
SOURCE_LIMIT = 30
PAIR_LIMIT = 5
SESSION_SECONDS = 7 * 24 * 60 * 60
PASSWORD_SLOTS = 2
PASSWORD_WAIT = 5.0
DUMMY_HASH = passwords.hash_password(secrets.token_urlsafe(32))
DB_ERRORS = (sqlite3.Error, psycopg.Error)
PROFILE_SQL = (
    "INSERT INTO participants (id, display_name, role, created_at, account_id) "
    "VALUES (:id, :name, :role, :now, :account) "
    "ON CONFLICT (account_id) DO UPDATE SET display_name = excluded.display_name "
    "RETURNING id, display_name, role"
)

logger = logging.getLogger("factory.sessions")


def token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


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

    def ready(self) -> bool:
        if self.closed:
            return False
        try:
            self.sessions.check(self.token)
        except FactoryError:
            return False
        except Exception:
            logger.exception("Проверка сеанса потока событий не выполнена")
            return False
        return True


class SessionStore:
    def __init__(self, db: Database, settings: Settings, registry: Any) -> None:
        self.db = db
        self.registry = registry
        self.secure = settings.cookie_secure
        self.cookie = "__Host-vibe_session" if self.secure else "vibe_session"
        self.limiter = LoginLimiter()
        self.password_slots = threading.BoundedSemaphore(PASSWORD_SLOTS)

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
            if account is None:
                status = self.registry.finish(None, None, False)
            else:
                status = self.registry.finish(account["account_id"], account["access_version"], valid)
            if status is None or status["is_test"]:
                raise invalid_credentials()
            return self._open(status, current_token)

    def _open(self, status: dict[str, Any], current_token: str | None) -> tuple[Participant, str]:
        token = secrets.token_urlsafe(32)
        profile = self._profile(status["account_id"], status["display_name"])
        expires_at = self.registry.session_open(
            token_hash(token), status["account_id"], status["access_version"],
            token_hash(current_token) if current_token else None,
        )
        if expires_at is None:
            raise invalid_credentials()
        return Participant(**profile, expires_at=expires_at.astimezone(UTC)), token

    def _profile(self, account_id: str, display_name: str) -> dict[str, Any]:
        try:
            with self.db.connection() as conn:
                profile = conn.fetchone(
                    "SELECT id, display_name, role FROM participants WHERE account_id = :account", {"account": account_id}
                )
            if profile is not None and profile["display_name"] == display_name:
                return profile
            with self.db.transaction() as conn:
                return conn.fetchone(
                    PROFILE_SQL,
                    {
                        "id": new_id("prt"),
                        "name": display_name,
                        "role": Role.admin.value,
                        "now": to_text(utcnow()),
                        "account": account_id,
                    },
                )
        except DB_ERRORS as error:
            logger.warning("Профиль участника фабрики недоступен: %s", type(error).__name__)
            raise access_unavailable() from None

    def logout(self, token: str | None) -> None:
        if not token:
            return
        account_id = self.registry.session_close(token_hash(token))
        if account_id is None:
            return
        try:
            self.registry.record_logout(account_id)
        except FactoryError:
            logger.warning("Событие выхода не записано в реестр доступа")

    def check(self, token: str | None) -> Session:
        if not token:
            raise unauthorized()
        status = self.registry.session_status(token_hash(token))
        if (
            status is None
            or status["state"] != "active"
            or status["is_test"]
            or status["session_version"] != status["access_version"]
        ):
            raise unauthorized()
        profile = self._profile(status["account_id"], status["display_name"])
        participant = Participant(**profile, expires_at=status["expires_at"].astimezone(UTC))
        return Session(participant, status["suspension_seq"], status["account_id"])

    def guard(self, token: str | None) -> StreamGuard:
        return StreamGuard(self, token)
