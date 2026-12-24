import sys
from dataclasses import dataclass

from . import agent, files, sandbox
from .checks import Blocked
from .research import cancellation, one

ACCEPTED = "agent_check"
UNSAFE = "Файл не прошёл проверку безопасности."
REASON_LIMIT = 2000


@dataclass(frozen=True)
class Check:
    task_id: str
    test_id: str
    test_sha: str
    sha256: str
    content: bytes
    request: None = None


def claim(conn, skip_stage: bool = False):
    task = one(conn, """
        SELECT t.id, t.step, t.mode, t.test_id, l.test_sha, x.file_sha256, x.content
        FROM qa.tasks t JOIN qa.plans l ON l.task_id = t.id AND l.version = t.plan_version
        LEFT JOIN qa.tests x ON x.id = t.test_id AND x.status = 'generated'
        WHERE t.kind = 'text' AND t.status = 'generating' AND t.step IN ('research', 'generate', 'verify')
          AND NOT (%s AND t.step <> 'verify' AND l.target->>'environment' = 'stage')
          AND NOT EXISTS (SELECT FROM qa.cancellations c WHERE c.task_id = t.id)
          AND NOT EXISTS (SELECT FROM qa.agent_runs a WHERE a.task_id = t.id AND a.status IN ('waiting', 'running'))
        ORDER BY t.updated_at, t.id LIMIT 1
    """, (skip_stage,))
    if not task:
        return None
    if task["step"] == "verify":
        if task["content"] is None:
            refuse(conn, task, "test_invalid")
            return None
        return Check(task["id"], task["test_id"], task["test_sha"], task["file_sha256"], bytes(task["content"]))
    if not sandbox.GATEWAY or task["mode"] != "live":
        refuse(conn, task, "model_configuration")
        return None
    if not agent.paid(conn):
        refuse(conn, task, "paid_operations_stopped")
        return None
    try:
        return agent.begin(conn, task["id"], "planner" if task["step"] == "research" else "generator")
    except Blocked as error:
        print(f"Агент для задачи {task['id']} не запущен: {error}", file=sys.stderr)
        refuse(conn, task, "agent_failed")
        return None


def current(conn, task: dict) -> bool:
    return cancellation(conn, task["id"]) is None and one(conn, """
        SELECT 1 FROM qa.tasks WHERE id = %s AND status = 'generating' AND step = %s AND test_id IS NOT DISTINCT FROM %s
    """, (task["id"], task["step"], task["test_id"])) is not None


def refuse(conn, task: dict, reason: str) -> None:
    with conn.transaction():
        if current(conn, task):
            agent.fail_task(conn, task["id"], reason)


def rejection(item: Check) -> str | None:
    try:
        files.scan(item.content)
    except files.Refused:
        return UNSAFE
    result = sandbox.check_file(item.test_id, sandbox.find_agent_image(item.test_sha), item.content)
    if result["ok"]:
        return None
    line = f", строка {result['line']}" if isinstance(result.get("line"), int) else ""
    detail = f" {agent.safe(result['detail'], 500)}" if result.get("detail") else ""
    return f"Скрипт проверки отклонил файл: {result['reason']}{line}.{detail}"


def verify(conn, item: Check) -> None:
    task = {"id": item.task_id, "step": "verify", "test_id": item.test_id}
    try:
        reason = rejection(item)
    except Exception as error:
        text = str(error) if isinstance(error, Blocked) else type(error).__name__
        print(f"Файл теста задачи {item.task_id} не проверен: {text}", file=sys.stderr)
        refuse(conn, task, "check_unavailable")
        return
    with conn.transaction():
        if not current(conn, task):
            return
        accepted = reason is None
        conn.execute("""
            INSERT INTO qa.verifications (task_id, plan_version, file_sha256, structure_ok, review_ok, reason)
            SELECT id, plan_version, %s, %s, %s, %s FROM qa.tasks WHERE id = %s
            ON CONFLICT (task_id, plan_version, file_sha256) DO NOTHING
        """, (item.sha256, accepted, True if accepted else None, reason[:REASON_LIMIT] if reason else ACCEPTED,
              item.task_id))
        decision = one(conn, """
            UPDATE qa.tests x SET status = CASE WHEN v.structure_ok THEN 'verified' ELSE 'rejected' END,
                   structure_ok = v.structure_ok, review_ok = v.review_ok, review_reason = v.reason,
                   checked_at = v.checked_at
            FROM qa.verifications v WHERE x.id = %s AND v.task_id = x.task_id AND v.plan_version = x.plan_version
              AND v.file_sha256 = x.file_sha256 RETURNING x.status, x.review_reason
        """, (item.test_id,))
        if decision["status"] == "verified":
            agent.event(conn, "test_changed", item.task_id, item.test_id, "verified", "Файл теста прошёл проверку.")
            agent.next_step(conn, item.task_id, "start", "Тест прошёл проверку, создаётся первый запуск.", item.test_id)
            return
        agent.event(conn, "test_changed", item.task_id, item.test_id, "rejected", decision["review_reason"])
        run = one(conn, """
            UPDATE qa.agent_runs SET outcome = 'rejected', reason = %s, test_id = NULL WHERE test_id = %s RETURNING id
        """, (decision["review_reason"][:300], item.test_id))
        if run:
            agent.event(conn, "agent_changed", item.task_id, run["id"], "finished", "generator: rejected.")
        agent.fail_task(conn, item.task_id, "test_rejected")
