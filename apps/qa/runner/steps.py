import sys
from dataclasses import dataclass

from . import agent, review, sandbox
from .checks import Blocked
from .research import cancellation, one

HEAL = """
    SELECT t.id, r.id AS run_id, x.scenario_id
    FROM qa.tasks t JOIN qa.runs r ON r.id = t.first_run_id JOIN qa.tests x ON x.id = r.test_id
    JOIN LATERAL (
        SELECT a.result, a.category FROM qa.attempts a
        WHERE a.run_id = r.id AND a.scenario_id = x.scenario_id AND a.status = 'finished' AND a.result <> 'passed'
        ORDER BY a.number DESC LIMIT 1
    ) e ON e.result = 'failed' AND e.category IN ('test', 'assertion')
    WHERE t.kind = 'text' AND t.status = 'ready' AND t.mode = 'live' AND r.status = 'finished'
      AND x.content IS NOT NULL AND x.research_id IS NULL AND x.scenario_id <> 'chat-reply'
      AND NOT (%s AND r.target->>'environment' = 'stage')
      AND NOT EXISTS (SELECT FROM qa.agent_runs a WHERE a.task_id = t.id AND a.kind = 'healer')
    ORDER BY r.finished_at, r.id LIMIT 1
"""


@dataclass(frozen=True)
class Check:
    task_id: str
    test_id: str
    test_sha: str
    sha256: str
    content: bytes
    request: None = None


def claim(conn, skip_stage: bool = False):
    if failed := one(conn, HEAL, (skip_stage,)):
        return claim_heal(conn, failed)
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


def claim_heal(conn, failed: dict):
    try:
        error = agent.describe_failure(conn, failed["run_id"], failed["scenario_id"])
        return agent.begin(conn, failed["id"], "healer", failed["run_id"], {"error": error})
    except Blocked as error:
        print(f"Healer для задачи {failed['id']} не запущен: {error}", file=sys.stderr)
        agent.decline(conn, failed["id"], failed["run_id"], str(error))
        return None


def current(conn, task: dict) -> bool:
    return cancellation(conn, task["id"]) is None and one(conn, """
        SELECT 1 FROM qa.tasks WHERE id = %s AND status = 'generating' AND step = %s AND test_id IS NOT DISTINCT FROM %s
    """, (task["id"], task["step"], task["test_id"])) is not None


def refuse(conn, task: dict, reason: str) -> None:
    with conn.transaction():
        if current(conn, task):
            agent.fail_task(conn, task["id"], reason)


def verify(conn, item: Check) -> None:
    task = {"id": item.task_id, "step": "verify", "test_id": item.test_id}
    try:
        reason, _ = review.inspect(item.test_id, item.test_sha, item.content)
    except Exception as error:
        text = str(error) if isinstance(error, Blocked) else type(error).__name__
        print(f"Файл теста задачи {item.task_id} не проверен: {text}", file=sys.stderr)
        refuse(conn, task, "check_unavailable")
        return
    with conn.transaction():
        if not current(conn, task):
            return
        decision = review.decide(conn, item.task_id, item.test_id, item.sha256, reason)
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
