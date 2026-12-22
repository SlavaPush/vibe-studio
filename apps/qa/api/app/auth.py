import asyncio
import hashlib
import hmac
import ipaddress
import math
import os
import secrets
import time
from collections import deque
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from threading import Lock
from uuid import uuid4

from fastapi import Request, Response

from access import passwords
from app.db import access_row, access_timeout, one
from app.errors import Error
from app.schemas import Actor, Login, Participant

WINDOW = 900


@dataclass
class Counter:
    pending: int = 0
    failures: deque = field(default_factory=deque)

    def check(self, limit, now):
        while self.failures and self.failures[0] <= now - WINDOW:
            self.failures.popleft()
        if len(self.failures) + self.pending >= limit:
            retry = math.ceil(self.failures[0] + WINDOW - now) if self.failures else 1
            raise Error("rate_limited", max(1, retry))


class LoginLimiter:
    def __init__(self):
        self.lock = Lock()
        self.secret = secrets.token_bytes(32)
        self.counters = {}
        self.cleanup_at = time.monotonic() + WINDOW
        self.trust_proxy = os.getenv("TRUST_PROXY_HEADERS", "false").lower() == "true"
        self.hops = int(os.getenv("PROXY_HOPS", "1"))
        self.source = os.getenv("CLIENT_IP_SOURCE", "xff_from_end")
        if self.hops < 1 or self.source not in (
            "xff_from_end", "xff_first", "true-client-ip", "cf-connecting-ip", "x-real-ip"
        ):
            raise ValueError("Неверные настройки доверенного прокси.")

    def address(self, request):
        peer = request.client.host if request.client else "unknown"
        if not self.trust_proxy:
            return peer
        if self.source in ("xff_from_end", "xff_first"):
            chain = [v.strip() for h in request.headers.getlist("x-forwarded-for") for v in h.split(",")]
            index = -self.hops if self.source == "xff_from_end" else 0
            value = chain[index] if len(chain) >= self.hops else ""
        else:
            value = request.headers.get(self.source, "").strip()
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            return peer

    def key(self, value):
        return hmac.digest(self.secret, value.encode(), "sha256")

    @contextmanager
    def attempt(self, request, login):
        address = self.address(request)
        source_key = self.key(address)
        pair_key = self.key(address + "/" + login.strip().lower())
        with self.lock:
            now = time.monotonic()
            if now >= self.cleanup_at:
                self.counters = {
                    k: c for k, c in self.counters.items()
                    if c.pending or (c.failures and c.failures[-1] > now - WINDOW)
                }
                self.cleanup_at = now + WINDOW
            source = self.counters.setdefault(source_key, Counter())
            source.check(30, now)
            pair = self.counters.setdefault(pair_key, Counter())
            pair.check(5, now)
            source.pending += 1
            pair.pending += 1
        outcome = None
        try:
            yield
        except Error as exc:
            outcome = exc.code
            raise
        else:
            outcome = "ok"
        finally:
            with self.lock:
                if outcome == "invalid_credentials":
                    now = time.monotonic()
                    source.failures.append(now)
                    pair.failures.append(now)
                elif outcome == "ok":
                    pair.failures.clear()
                for key, counter in ((source_key, source), (pair_key, pair)):
                    counter.pending -= 1
                    if not counter.pending and not counter.failures:
                        del self.counters[key]


@dataclass(frozen=True)
class Session:
    actor: Actor
    suspension_seq: int
    participant: Participant


def token_hash(request):
    token = request.cookies.get(request.app.state.cookie, "")
    return hashlib.sha256(token.encode()).digest() if token else None


async def save_profile(conn, account):
    return await one(conn, """
        INSERT INTO qa.profiles (id, account_id, display_name) VALUES (%s, %s, %s)
        ON CONFLICT (account_id) DO UPDATE SET display_name = excluded.display_name
        RETURNING id, display_name
    """, ("prt_" + uuid4().hex, account["account_id"], account["display_name"]))


async def session(request: Request) -> Session:
    digest = token_hash(request)
    if not digest:
        raise Error("unauthorized")
    async with access_timeout(), request.app.state.pool.connection() as conn:
        status = await one(conn, "SELECT * FROM access.session_status(%s)", (digest,))
        if (
            not status or status["state"] != "active" or status["is_test"]
            or status["session_version"] != status["access_version"]
        ):
            raise Error("unauthorized")
        profile = await one(
            conn, "SELECT id, display_name FROM qa.profiles WHERE account_id = %s", (status["account_id"],)
        )
        if not profile or profile["display_name"] != status["display_name"]:
            profile = await save_profile(conn, status)
    actor = Actor(**profile)
    return Session(actor, status["suspension_seq"], Participant(**profile, expires_at=status["expires_at"]))


async def login(request: Request, response: Response, body: Login) -> Participant:
    state = request.app.state
    with state.limiter.attempt(request, body.login):
        account = await access_row(
            state.pool, "SELECT * FROM access.login_lookup(%s)", (passwords.normalize_login(body.login),)
        )
        stored = account["password_hash"] if account else state.dummy_hash
        try:
            await asyncio.wait_for(state.slots.acquire(), 5)
        except TimeoutError:
            raise Error("access_unavailable") from None
        check = asyncio.create_task(asyncio.to_thread(passwords.verify_password, body.password, stored))
        check.add_done_callback(lambda _: state.slots.release())
        valid = await asyncio.shield(check)
        args = (account["account_id"], account["access_version"], valid) if account else (None, None, False)
        status = await access_row(state.pool, "SELECT * FROM access.login_finish(%s, %s, %s)", args)
        if not status or status["is_test"]:
            raise Error("invalid_credentials")
        token = secrets.token_urlsafe(32)
        async with access_timeout(), state.pool.connection() as conn, conn.transaction():
            profile = await save_profile(conn, status)
            saved = await one(conn, "SELECT access.session_open(%s, %s, %s, %s) AS expires_at", (
                hashlib.sha256(token.encode()).digest(), status["account_id"], status["access_version"], token_hash(request),
            ))
        if not saved["expires_at"]:
            raise Error("invalid_credentials")
    response.set_cookie(state.cookie, token, max_age=604800, secure=state.secure, httponly=True, samesite="lax")
    return Participant(**profile, **saved)


async def logout(request: Request):
    state = request.app.state
    if digest := token_hash(request):
        row = await access_row(state.pool, "SELECT access.session_close(%s) AS account_id", (digest,))
        if row["account_id"]:
            with suppress(Error):
                await access_row(state.pool, "SELECT access.record_logout(%s)", (row["account_id"],))
    response = Response(status_code=204)
    response.delete_cookie(state.cookie, secure=state.secure, httponly=True, samesite="lax")
    return response
