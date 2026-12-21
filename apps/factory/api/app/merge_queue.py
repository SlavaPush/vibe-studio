import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.db import Connection, from_text, to_text
from app.schemas import MergeQueueEntry, MergeQueueState, TaskStatus
from app.tasks import TaskStore

S = TaskStatus
MERGING = (
    "EXISTS (SELECT 1 FROM operations o WHERE o.task_id = t.id AND o.kind = 'merge_pr' AND o.release_id IS NULL "
    "AND o.status IN ('started', 'unknown'))"
)
ROWS = (
    f"SELECT t.id, t.status, t.base_sha, t.head_sha, t.merge_sha, t.owner_review, t.merge_ready_at, t.merge_check, "
    f"{MERGING} AS merging FROM tasks t WHERE t.status IN ('awaiting_integration', 'needs_attention') "
    f"AND (t.merge_ready_at IS NOT NULL OR t.merge_sha IS NOT NULL OR {MERGING})"
)


@dataclass(frozen=True)
class Row:
    id: str
    status: S
    base_sha: str | None
    head_sha: str | None
    merge_sha: str | None
    awaiting_owner: bool
    ready_at: datetime | None
    check: dict[str, Any]
    merging: bool

    def occupies(self, holder: str | None) -> bool:
        if self.merging:
            return True
        if self.merge_sha:
            return self.check.get("final") != self.merge_sha
        return self.id == holder and self.status == S.awaiting_integration and not self.awaiting_owner

    @property
    def ready(self) -> bool:
        return (
            self.status == S.awaiting_integration and self.ready_at is not None and not self.merge_sha
            and not self.awaiting_owner
        )


def merge_check(conn: Connection, task_id: str) -> dict[str, Any] | None:
    row = conn.fetchone("SELECT merge_check FROM tasks WHERE id = :id", {"id": task_id})
    return json.loads(row["merge_check"]) if row and row["merge_check"] else None


class MergeQueue:
    def __init__(self, store: TaskStore) -> None:
        self.store = store

    def holder(self, conn: Connection) -> str | None:
        return conn.fetchone("SELECT merge_task_id FROM scheduler WHERE id = 1")["merge_task_id"]

    def rows(self, conn: Connection) -> list[Row]:
        found = []
        for row in conn.fetchall(ROWS):
            owner = json.loads(row["owner_review"]) if row["owner_review"] else None
            found.append(
                Row(
                    id=row["id"], status=S(row["status"]), base_sha=row["base_sha"], head_sha=row["head_sha"],
                    merge_sha=row["merge_sha"],
                    awaiting_owner=bool(
                        owner and owner.get("state") == "requested" and owner.get("head_sha") == row["head_sha"]
                    ),
                    ready_at=from_text(row["merge_ready_at"]) if row["merge_ready_at"] else None,
                    check=json.loads(row["merge_check"]) if row["merge_check"] else {},
                    merging=bool(row["merging"]),
                )
            )
        return found

    def order(self, rows: list[Row]) -> list[Row]:
        return sorted((row for row in rows if row.ready), key=lambda row: (row.ready_at, row.id))

    def merging(self, conn: Connection) -> str | None:
        return next((row.id for row in self.rows(conn) if row.merging), None)

    def blocked(self, conn: Connection) -> str | None:
        blocked = self.store.queue_state(conn)["release_blocked_by"]
        if not blocked:
            return None
        release = self.store.load_candidate(conn, blocked)
        if release is not None and release.revert is not None and release.revert.status == "merged":
            return None
        return blocked

    def claim(self, conn: Connection, task_id: str, now: datetime) -> str | None:
        conn.execute(
            "UPDATE tasks SET merge_ready_at = :now WHERE id = :id AND merge_ready_at IS NULL",
            {"now": to_text(now), "id": task_id},
        )
        holder = self.holder(conn)
        rows = self.rows(conn)
        busy = next((row for row in rows if row.id != task_id and row.occupies(holder)), None)
        if busy is not None:
            return f"Место слияния занято задачей {busy.id}."
        blocked = self.blocked(conn)
        if blocked is not None:
            return f"Слияния остановлены до проверки revert-PR выпуска {blocked}."
        order = self.order(rows)
        if not order or order[0].id != task_id:
            first = order[0].id if order else "нет"
            return f"Раньше в очереди слияний задача {first}."
        if holder != task_id:
            conn.execute("UPDATE scheduler SET merge_task_id = :id WHERE id = 1", {"id": task_id})
        return None

    def state(self, conn: Connection) -> MergeQueueState:
        holder = self.holder(conn)
        rows = self.rows(conn)
        blocked = self.blocked(conn)
        busy = [row for row in rows if row.occupies(holder)]
        entries = []
        for row in busy:
            state = "merging" if row.merging else "verifying" if row.merge_sha else "active"
            entries.append(self._entry(row, state, None, None))
        first = busy[0].id if busy else None
        for position, row in enumerate((row for row in self.order(rows) if row not in busy), 1):
            if first is not None:
                reason = f"Место слияния занято задачей {first}."
            elif blocked is not None:
                reason = f"Слияния остановлены до проверки revert-PR выпуска {blocked}."
            else:
                reason = "Ждёт следующего прохода очереди." if position == 1 else "Ждёт задач, готовых раньше."
            entries.append(self._entry(row, "waiting", position, reason))
        for row in rows:
            if row.awaiting_owner and not row.merge_sha and row.status == S.awaiting_integration and row not in busy:
                entries.append(self._entry(row, "awaiting_owner", None, "Ждёт одобрения владельца: место не занимает."))
        return MergeQueueState(slot_task_id=first, release_blocked_by=blocked, entries=entries)

    def _entry(self, row: Row, state: str, position: int | None, reason: str | None) -> MergeQueueEntry:
        return MergeQueueEntry(
            task_id=row.id, state=state, position=position, wait_reason=reason, ready_at=row.ready_at,
            base_sha=row.base_sha, head_sha=row.head_sha, merge_sha=row.merge_sha,
        )
