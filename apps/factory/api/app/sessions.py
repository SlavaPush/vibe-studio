import hashlib
import ipaddress
import logging
import secrets
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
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
        self.password_slots = threading.BoundedSemaphore(PASSWORD_SLOTS)

    @contextmanager
    def _attempt(self, source: str, login: str) -> Iterator[None]:
        attempt = self.registry.login_begin(token_hash(source), token_hash(f"{source}\n{login.strip().lower()}"))
        if attempt["attempt_id"] is None:
            raise rate_limited("Слишком много попыток входа. Повторите позже.", attempt["retry_after"])
        outcome = "released"
        try:
            yield
            outcome = "ok"
        except FactoryError as error:
            if error.code == ErrorCode.invalid_credentials:
                outcome = "denied"
            raise
        finally:
            try:
                self.registry.login_end(attempt["attempt_id"], outcome)
            except FactoryError:
                logger.warning("Исход попытки входа не записан в реестр доступа")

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
        with self._attempt(source, request.login):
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
