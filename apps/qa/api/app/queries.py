from datetime import datetime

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


async def overview(conn):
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
                   ARRAY(SELECT to_jsonb(v) FROM versions v ORDER BY environment DESC) AS environments,
                   CASE WHEN heartbeat IS NULL OR heartbeat < statement_timestamp() - interval '10 seconds'
                          THEN 'offline'
                        WHEN EXISTS (SELECT FROM qa.runs WHERE status = 'running') THEN 'busy'
                        ELSE 'idle' END AS runner,
                   ARRAY(SELECT to_jsonb(q) - 'created_at' FROM queue q ORDER BY created_at, object_id) AS queue,
                   (SELECT jsonb_build_object('kind', kind, 'object_id', object_id, 'initiator', initiator,
                                              'waiting_for', NULL) FROM stage WHERE state = 'held') AS stage_holder,
                   ARRAY(SELECT to_jsonb(s) FROM saved s) AS saved
            FROM qa.runner
        """)
    return Overview(
        last_event_id=row["last_event_id"], environments=[environment_status(env) for env in row["environments"]],
        runner=row["runner"], queue=row["queue"], stage_holder=row["stage_holder"], saved=row["saved"],
        examples=[], comparison=None, coverage=None, limits=None,
    )


async def report(conn, run_id):
    row = await one(conn, """
        SELECT t.scenario_id FROM qa.runs r JOIN qa.tests t ON t.id = r.test_id WHERE r.id = %s
    """, (run_id,))
    if not row:
        raise Error("not_found")
    return Report(
        run_id=run_id, attempts=[], results=[], files=[], explanation=None,
        usage={"calls": [], "cost_usd": 0, "chat": [] if row["scenario_id"] == "chat-reply" else None},
        timing={"queue_ms": None, "generation_ms": 0, "execution_ms": None, "human_wait_ms": 0},
    )
