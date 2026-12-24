from . import files, sandbox
from .checks import clean
from .research import one

ACCEPTED = "agent_check"
UNSAFE = "Файл не прошёл проверку безопасности."
HIDDEN = "Скрыто: значение не прошло проверку безопасности."
REASON_LIMIT = 2000


def safe(value: str, limit: int) -> str:
    value = clean(value, limit)
    try:
        files.scan(value.encode())
    except files.Refused:
        return HIDDEN
    return value


def inspect(ident: str, test_sha: str, content: bytes) -> tuple[str | None, int | None]:
    try:
        files.scan(content)
    except files.Refused:
        return UNSAFE, None
    result = sandbox.check_file(ident, sandbox.find_agent_image(test_sha), content)
    if result["ok"]:
        return None, result.get("expects")
    line = f", строка {result['line']}" if isinstance(result.get("line"), int) else ""
    detail = f" {safe(result['detail'], 500)}" if result.get("detail") else ""
    return f"Скрипт проверки отклонил файл: {result['reason']}{line}.{detail}", None


def decide(conn, task_id: str, test_id: str, sha256: str, reason: str | None) -> dict:
    accepted = reason is None
    conn.execute("""
        INSERT INTO qa.verifications (task_id, plan_version, file_sha256, structure_ok, review_ok, reason)
        SELECT id, plan_version, %s, %s, %s, %s FROM qa.tasks WHERE id = %s
        ON CONFLICT (task_id, plan_version, file_sha256) DO NOTHING
    """, (sha256, accepted, True if accepted else None, reason[:REASON_LIMIT] if reason else ACCEPTED, task_id))
    return one(conn, """
        UPDATE qa.tests x SET status = CASE WHEN v.structure_ok THEN 'verified' ELSE 'rejected' END,
               structure_ok = v.structure_ok, review_ok = v.review_ok, review_reason = v.reason,
               checked_at = v.checked_at
        FROM qa.verifications v WHERE x.id = %s AND v.task_id = x.task_id AND v.plan_version = x.plan_version
          AND v.file_sha256 = x.file_sha256 RETURNING x.status, x.review_reason
    """, (test_id,))
