import json
from datetime import datetime

from apps.qa.runner import files
from app.db import access_timeout, many, one
from app.errors import Error
from app.schemas import EnvironmentStatus, Overview, Report, Run, Task

TASKS = """
    SELECT t.id, jsonb_build_object('id', t.author_id, 'display_name', t.author_name) AS author,
           t.created_at, t.updated_at, t.version, t.kind, t.text, t.scenario_id, t.target,
           t.mode, t.status, t.step, t.question, t.reason, t.plan_version, t.test_id,
           t.first_run_id, t.history, c.actor, c.at, c.reason AS cancel_reason
    FROM qa.tasks t LEFT JOIN qa.cancellations c ON c.task_id = t.id
"""
TEST_COLUMNS = """
    id, task_id, plan_version, scenario_id, created_at, status, path, file_sha256, assertions, observations,
    structure_ok, review_ok, review_reason, checked_at
"""
REDACTED = "Скрыто: значение не прошло проверку безопасности."


def unsafe(value):
    try:
        files.scan(json.dumps(value, ensure_ascii=False, default=str).encode())
    except files.Refused:
        return True
    return False


def public_test(row):
    row["assertions"] = [item | {"condition": REDACTED} if unsafe(item.get("condition")) else item
                         for item in row["assertions"]]
    row["observations"] = [item | {"expected": None, "observed": None}
                           if unsafe([item.get("expected"), item.get("observed")]) else item
                           for item in row["observations"]]
    if row["review_reason"] and unsafe(row["review_reason"]):
        row["review_reason"] = REDACTED
    return row


RUNS = """
    SELECT r.id, r.task_id, r.test_id, r.plan_version, r.source_run_id,
           jsonb_build_object('id', r.initiator_id, 'display_name', r.initiator_name) AS initiator,
           r.created_at, r.started_at, r.finished_at, r.version, r.status, r.target, r.test_sha,
           r.file_sha256, r.image, r.playwright, r.chromium, r.observations, r.conclusion,
           r.reasons, c.actor, c.at, c.reason AS cancel_reason
    FROM qa.runs r LEFT JOIN qa.cancellations c ON c.run_id = r.id
"""


def with_cancel(row):
    if row is None:
        raise Error("not_found")
    actor, at, reason = row.pop("actor"), row.pop("at"), row.pop("cancel_reason")
    row["cancel"] = {"actor": actor, "at": at, "reason": reason} if at else None
    return row


async def task(conn, task_id, *, lock=False) -> Task:
    if lock:
        await conn.execute("SELECT id FROM qa.tasks WHERE id = %s FOR UPDATE", (task_id,))
    row = await one(conn, TASKS + " WHERE t.id = %s", (task_id,))
    return Task(**with_cancel(row))


async def run(conn, run_id, *, lock=False) -> Run:
    if lock:
        await conn.execute("SELECT id FROM qa.runs WHERE id = %s FOR UPDATE", (run_id,))
    row = await one(conn, RUNS + " WHERE r.id = %s", (run_id,))
    return Run(**with_cancel(row))


async def tasks(conn):
    rows = await many(conn, TASKS + " ORDER BY t.created_at DESC, t.id DESC")
    return [Task(**with_cancel(row)) for row in rows]


async def runs(conn, task_id, commit_sha):
    rows = await many(conn, RUNS + """
        WHERE (%s::text IS NULL OR r.task_id = %s)
          AND (%s::text IS NULL OR r.target->>'commit_sha' = %s)
        ORDER BY r.created_at DESC, r.id DESC
    """, (task_id, task_id, commit_sha, commit_sha))
    return [Run(**with_cancel(row)) for row in rows]


ENVIRONMENTS = """
    SELECT e.environment, v.version_no, v.commit_sha, v.base_sha, v.release_ref,
           m.commit_sha AS commit, m.instance, m.checked_at
    FROM (VALUES ('stage'), ('demo-a')) AS e(environment)
    LEFT JOIN environments.current() v USING (environment)
    LEFT JOIN qa.measurements m ON m.environment = e.environment AND m.version_no = v.version_no
"""


def environment_status(row):
    target = None
    if row["version_no"] is None:
        status = "unregistered"
    else:
        target = {k: row[k] for k in ("environment", "version_no", "commit_sha", "base_sha", "release_ref")}
        if not row["commit"] or not row["instance"]:
            status = "unavailable"
        elif row["commit"] != row["commit_sha"]:
            status = "mismatch"
        else:
            status = "ready"
    checked_at = row["checked_at"]
    return EnvironmentStatus(
        environment=row["environment"], target=target, status=status, commit=row["commit"], instance=row["instance"],
        checked_at=datetime.fromisoformat(checked_at) if isinstance(checked_at, str) else checked_at,
    )


async def environment(conn, name):
    async with access_timeout():
        row = await one(conn, ENVIRONMENTS + " WHERE e.environment = %s", (name,))
    return environment_status(row)


CHAT_QUOTA = """
    SELECT greatest(0, 20 - count(*)) AS total_remaining,
           greatest(0, 5 - count(*) FILTER (WHERE initiator_id = %s)) AS participant_remaining,
           statement_timestamp() AS reserved_at,
           extract(epoch FROM date_trunc('day', statement_timestamp(), 'UTC')
                   + interval '24 hours' - statement_timestamp()) AS remaining
    FROM qa.runs r JOIN qa.tests t ON t.id = r.test_id
    WHERE t.scenario_id = 'chat-reply' AND r.created_at >= date_trunc('day', statement_timestamp(), 'UTC')
"""


COVERAGE = """
    SELECT jsonb_build_object('catalog_sha', c.catalog_sha, 'total', cardinality(c.scenario_ids), 'verified', (
        SELECT count(*) FROM unnest(c.scenario_ids) AS s(id)
        WHERE EXISTS (SELECT FROM qa.saved_scenarios v WHERE v.scenario_id = s.id AND v.test_sha = c.catalog_sha)
           OR EXISTS (SELECT FROM qa.tests t JOIN qa.plans p ON p.task_id = t.task_id AND p.version = t.plan_version
                      WHERE t.status = 'verified' AND t.scenario_id = s.id AND p.test_sha = c.catalog_sha)
    )) FROM qa.catalog c
"""
EXAMPLES = [
    {"text": "Проверь сохранение модели", "environment": "demo-a"},
    {"text": "После обновления вкладки должна остаться выбранная текстовая модель.", "environment": "demo-a"},
    {"text": "Неотправленный текст в поле «Сообщение» должен остаться после обновления вкладки.", "environment": "stage"},
    {"text": "Проверь, что чат правильно отвечает на вопросы", "environment": "stage"},
]


async def overview(conn, participant_id):
    async with access_timeout():
        row = await one(conn, f"""
            WITH versions AS ({ENVIRONMENTS}), stage AS (
                SELECT * FROM environments.stage_queue()
            ), queue AS (
                SELECT created_at, 'run' AS kind, id AS object_id, initiator_name AS initiator,
                       CASE WHEN status = 'queued' THEN 'browser' ELSE 'stage' END AS waiting_for
                FROM qa.runs r WHERE status IN ('queued', 'waiting_environment')
                  AND NOT EXISTS (SELECT FROM qa.cancellations WHERE run_id = r.id)
                UNION ALL
                SELECT requested_at, kind, object_id, initiator, 'stage'
                FROM stage WHERE kind <> 'run' AND state = 'waiting'
            ), saved AS (
                SELECT scenario_id, title, test_sha, file_sha256, checks FROM qa.saved_scenarios ORDER BY scenario_id
            )
            SELECT (SELECT coalesce(max(event_id), 0) FROM qa.events) AS last_event_id,
                   ({COVERAGE}) AS coverage,
                   ARRAY(SELECT to_jsonb(v) FROM versions v ORDER BY environment DESC) AS environments,
                   CASE WHEN heartbeat IS NULL OR heartbeat < statement_timestamp() - interval '10 seconds'
                          THEN 'offline'
                        WHEN EXISTS (SELECT FROM qa.runs WHERE status = 'running') THEN 'busy'
                        ELSE 'idle' END AS runner,
                   ARRAY(SELECT to_jsonb(q) - 'created_at' FROM queue q ORDER BY created_at, object_id) AS queue,
                   (SELECT jsonb_build_object('kind', kind, 'object_id', object_id, 'initiator', initiator,
                                              'waiting_for', NULL) FROM stage WHERE state = 'held') AS stage_holder,
                   ARRAY(SELECT to_jsonb(s) FROM saved s) AS saved,
                   access.paid_operations_allowed() AS paid_allowed, q.resets_at,
                   to_jsonb(q) - 'resets_at' AS tasks, to_jsonb(c) - 'reserved_at' - 'remaining' AS chat_reply
            FROM qa.runner, qa.task_quota(%s, statement_timestamp()) q, ({CHAT_QUOTA}) c
        """, (participant_id, participant_id))
    return Overview(
        last_event_id=row["last_event_id"], environments=[environment_status(env) for env in row["environments"]],
        runner=row["runner"], queue=row["queue"], stage_holder=row["stage_holder"], saved=row["saved"],
        examples=EXAMPLES, comparison=None, coverage=row["coverage"],
        limits=None if row["paid_allowed"] is None else {
            key: row[key] for key in ("paid_allowed", "resets_at", "tasks", "chat_reply")
        },
    )


def scenario_results(checks, attempts, finished):
    completed = {item["scenario_id"]: item for item in attempts if item["status"] == "finished"}
    results = []
    for check in checks:
        if check["selection"] != "required":
            continue
        scenario = check["scenario_id"]
        attempt = completed.get(scenario)
        if not attempt and not finished:
            continue
        result, category, reasons = "missing", None, ["missing"]
        if attempt:
            result, category, reasons = attempt["result"], attempt["category"], attempt["reasons"]
            if result == "failed":
                result, reasons = "blocked", [*reasons, "retry_missing"]
                if category == "assertion":
                    category = "unknown"
            elif result == "blocked" and attempt["omission"]:
                result = attempt["omission"]
        results.append({"scenario_id": scenario, "result": result, "category": category, "flaky": False, "reasons": reasons})
    return results


async def report(conn, run_id):
    row = await one(conn, """
        SELECT t.scenario_id, p.checks, r.status, r.task_id, r.source_run_id, k.kind,
               round(extract(epoch FROM r.started_at - r.created_at) * 1000)::bigint AS queue_ms,
               round(extract(epoch FROM r.finished_at - r.started_at) * 1000)::bigint AS execution_ms
        FROM qa.runs r JOIN qa.tests t ON t.id = r.test_id
        JOIN qa.plans p ON p.task_id = r.task_id AND p.version = r.plan_version
        JOIN qa.tasks k ON k.id = r.task_id WHERE r.id = %s
    """, (run_id,))
    if not row:
        raise Error("not_found")
    unmeasured = None if row["kind"] == "text" and not row["source_run_id"] else 0
    attempts = await many(conn, """
        SELECT id, run_id, scenario_id, number, status, result, started_at, finished_at, duration_ms,
               assertion_id, expected, actual, category, reasons, steps, omission
        FROM qa.attempts WHERE run_id = %s ORDER BY started_at, id
    """, (run_id,))
    results = scenario_results(row["checks"], attempts, row["status"] == "finished")
    for attempt in attempts:
        del attempt["omission"]
    files = await many(conn, """
        SELECT id, run_id, attempt_id, kind, size_bytes, sha256, created_at, available_at, expires_at, status, reason,
               expires_at <= statement_timestamp() AS expired
        FROM qa.evidence_access WHERE run_id = %s ORDER BY created_at, id
    """, (run_id,))
    for file in files:
        if file.pop("expired") and file["status"] != "expired":
            await conn.execute("SELECT qa.hide_evidence(%s, 'expired')", (file["id"],))
            file.update(status="expired", reason="expired")
    calls = [] if row["source_run_id"] else await many(conn, """
        SELECT model, input_tokens, output_tokens, cost_usd,
               CASE WHEN state = 'sent' THEN 'unknown' ELSE state END AS outcome
        FROM qa.model_calls WHERE task_id = %s AND state NOT IN ('reserved', 'cancelled') ORDER BY id
    """, (row["task_id"],))
    costs = [call["cost_usd"] for call in calls]
    return Report(
        run_id=run_id, attempts=attempts, results=results, files=files, explanation=None,
        usage={"calls": calls, "cost_usd": None if None in costs else sum(costs),
               "chat": [] if row["scenario_id"] == "chat-reply" else None},
        timing={"queue_ms": row["queue_ms"], "generation_ms": unmeasured, "execution_ms": row["execution_ms"],
                "human_wait_ms": unmeasured},
    )


async def evidence(conn, run_id, file_id):
    row = await one(conn, """
        SELECT *, available_at <= statement_timestamp() AS ready, expires_at <= statement_timestamp() AS expired
        FROM qa.evidence_access WHERE run_id = %s AND id = %s
    """, (run_id, file_id))
    if not row:
        raise Error("not_found")
    if row["expired"] or row["status"] == "expired":
        if row["status"] != "expired":
            await conn.execute("SELECT qa.hide_evidence(%s, 'expired')", (file_id,))
        raise Error("file_expired")
    if row["status"] == "withheld":
        raise Error("file_withheld")
    if row["status"] != "available" or not row["ready"]:
        raise Error("file_pending")
    return row
