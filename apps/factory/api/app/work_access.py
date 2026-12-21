import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from app.db import Connection, Database, utcnow

if TYPE_CHECKING:
    from app.config import Settings
    from app.tasks import TaskStore

logger = logging.getLogger("factory.access")

POLL_SECONDS = 5.0
PAID_STOPPED = "Новые платные операции остановлены владельцем."
LOST = {
    "suspended": "доступ автора задачи приостановлен",
    "revoked": "доступ автора задачи отозван",
    "closed": "доступ автора задачи закрыт",
    "changed": "доступ автора задачи приостанавливался после её постановки",
    "missing": "учётная запись автора задачи не найдена в реестре",
    "legacy": "автор задачи не связан с учётной записью реестра",
}
AUTHOR_SQL = (
    "SELECT p.account_id, t.suspension_seq FROM tasks t JOIN participants p ON p.id = t.owner_id WHERE t.id = :id"
)


class Verdict(StrEnum):
    allowed = "allowed"
    lost = "lost"
    unknown = "unknown"
    paid_stopped = "paid_stopped"


@dataclass(frozen=True)
class Access:
    verdict: Verdict
    reason: str | None = None


ALLOWED = Access(Verdict.allowed)
UNKNOWN = Access(Verdict.unknown)


class AccessLost(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PaidStopped(Exception):
    pass


class AccessUnknown(Exception):
    pass


def judge(account_id: str | None, seq: int | None, status: dict[str, Any] | None) -> Access:
    if account_id is None or seq is None:
        return Access(Verdict.lost, LOST["legacy"])
    if status is None or status.get("is_test"):
        return Access(Verdict.lost, LOST["missing"])
    if status["state"] != "active":
        return Access(Verdict.lost, LOST.get(status["state"], LOST["closed"]))
    if status["suspension_seq"] != seq:
        return Access(Verdict.lost, LOST["changed"])
    return ALLOWED


class WorkAccess:
    def __init__(self, db: Database, registry: Any, poll_seconds: float = POLL_SECONDS) -> None:
        self.db = db
        self.registry = registry
        self.poll_seconds = poll_seconds

    def author(self, task_id: str, conn: Connection | None = None) -> tuple[str | None, int | None] | None:
        if conn is None:
            with self.db.connection() as own:
                row = own.fetchone(AUTHOR_SQL, {"id": task_id})
        else:
            row = conn.fetchone(AUTHOR_SQL, {"id": task_id})
        return None if row is None else (row["account_id"], row["suspension_seq"])

    def _ask(self, call: Callable[[], Any]) -> Any:
        if self.registry is None:
            return None
        try:
            return call()
        except Exception as error:
            logger.warning("Реестр доступа не ответил на проверку работы: %s", type(error).__name__)
            return None

    def account(self, account_id: str | None, seq: int | None, *, paid: bool = False) -> Access:
        if account_id is None or seq is None:
            return judge(account_id, seq, None)
        answer = self._ask(lambda: self.registry.work_status(account_id))
        if answer is None:
            return UNKNOWN
        paid_allowed, status = answer
        found = judge(account_id, seq, status)
        if found.verdict == Verdict.allowed and paid and not paid_allowed:
            return Access(Verdict.paid_stopped, PAID_STOPPED)
        return found

    def check(self, task_id: str, *, author: bool = True, paid: bool = False, conn: Connection | None = None) -> Access:
        if author:
            found = self.author(task_id, conn)
            if found is None:
                return Access(Verdict.lost, LOST["missing"])
            return self.account(*found, paid=paid)
        if not paid:
            return ALLOWED
        allowed = self._ask(lambda: self.registry.paid_allowed())
        if allowed is None:
            return UNKNOWN
        return ALLOWED if allowed else Access(Verdict.paid_stopped, PAID_STOPPED)

    def permit(self, task_id: str, *, author: bool = True, wait: threading.Event | None = None) -> None:
        while True:
            found = self.check(task_id, author=author, paid=True)
            if found.verdict == Verdict.allowed:
                return
            if found.verdict == Verdict.lost:
                raise AccessLost(found.reason)
            if found.verdict == Verdict.paid_stopped:
                raise PaidStopped(found.reason)
            if wait is None or wait.wait(self.poll_seconds):
                raise AccessUnknown()

    def admit(self, task_id: str, cancel: threading.Event) -> Access:
        while True:
            found = self.check(task_id)
            if found.verdict != Verdict.unknown or cancel.wait(self.poll_seconds):
                return found

    def statuses(self, account_ids: list[str]) -> dict[str, dict[str, Any] | None] | None:
        if not account_ids:
            return {}
        return self._ask(lambda: self.registry.statuses(account_ids))


class AccessWatch:
    def __init__(
        self,
        settings: "Settings",
        store: "TaskStore",
        clock: Callable[[], datetime] = utcnow,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.interval = settings.access_check_seconds
        self.slot_interval = settings.slot_check_seconds
        self.spec_wait = timedelta(minutes=settings.spec_wait_minutes)
        self.clock = clock
        self.monotonic = monotonic
        self._next_slot: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None and not self._stop.is_set():
            self._thread = threading.Thread(target=self._loop, name="access-watch", daemon=True)
            self._thread.start()

    def shutdown(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                logger.warning("access watch is still running at shutdown")

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            if self._stop.wait(self.interval):
                return

    def run_once(self) -> None:
        for name, step in (("sweep", self.sweep), ("rework", self.resume_reworks), ("slots", self.slots)):
            if self._stop.is_set():
                return
            try:
                step()
            except Exception:
                logger.exception("Фоновая проверка %s не выполнена", name)

    def sweep(self) -> list[str]:
        rows = self.store.cancellable_work()
        accounts = sorted({row["account_id"] for row in rows if row["account_id"] and row["suspension_seq"] is not None})
        statuses = self.store.access.statuses(accounts) if accounts else {}
        cancelled = []
        for row in rows:
            account, seq = row["account_id"], row["suspension_seq"]
            if account and seq is not None and statuses is None:
                continue
            found = judge(account, seq, (statuses or {}).get(account) if account else None)
            if found.verdict == Verdict.lost and self.store.cancel_lost(row["id"], found.reason):
                cancelled.append(row["id"])
        return cancelled

    def resume_reworks(self) -> list[str]:
        started = []
        for task_id, wait in self.store.deferred_reworks():
            found = self.store.access.check(task_id)
            if found.verdict != Verdict.unknown and self.store.settle_rework(task_id, wait, found):
                started.append(task_id)
        return started

    def slots(self) -> str | None:
        now = self.monotonic()
        if self._next_slot is not None and now < self._next_slot:
            return None
        self._next_slot = now + self.slot_interval
        return self.store.release_stale_slot(self.clock(), self.spec_wait)
