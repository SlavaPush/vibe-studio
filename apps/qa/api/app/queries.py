import json
import os
import re
from datetime import datetime

from apps.qa.runner import files, verdict
from apps.qa.runner.catalog import SCENARIOS
from app.db import access_timeout, many, one
from app.errors import Error
from app.schemas import EnvironmentStatus, Overview, Preview, Publication, Report, Run, Task

TASKS = """
    SELECT t.id, jsonb_build_object('id', t.author_id, 'display_name', t.author_name) AS author,
           t.created_at, t.updated_at, t.version, t.kind, t.text, t.target,
           CASE WHEN t.kind = 'saved' THEN ARRAY(
               SELECT s.scenario_id FROM qa.tests s WHERE s.task_id = t.id ORDER BY s.scenario_id
           ) END AS scenario_ids,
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


async def agent_runs(conn, task_id):
    rows = await many(conn, """
        SELECT id, task_id, plan_version, run_id, kind, provider, model, fallback_of, status, outcome, reason, created_at,
               started_at, finished_at, turns, cost_usd, plan_md, test_id, diff, summary, next_run_id
        FROM qa.agent_runs WHERE task_id = %s ORDER BY created_at, id
    """, (task_id,))
    return [row | {key: REDACTED for key in ("reason", "plan_md", "diff", "summary") if row[key] and unsafe(row[key])}
            for row in rows]


async def heal(conn, task_id, run_id):
    found = [row for row in await agent_runs(conn, task_id) if row["kind"] == "healer" and row["run_id"] == run_id]
    return found[-1] if found else None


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
    FROM (VALUES ('stage'), ('prod')) AS e(environment)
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
    )) FROM qa.catalog c LIMIT 1
"""
LATEST = """
    SELECT jsonb_build_object(
        'environment', e.environment, 'task_id', r.task_id, 'run_id', r.id, 'finished_at', r.finished_at,
        'attempts', ARRAY(
            SELECT jsonb_build_object('status', a.status, 'number', a.number, 'result', a.result, 'reasons', a.reasons,
                                      'category', a.category, 'assertion_id', a.assertion_id, 'omission', a.omission)
            FROM qa.attempts a WHERE a.run_id = r.id AND a.scenario_id = v.scenario_id
        ))
    FROM (VALUES ('stage'), ('prod')) AS e(environment) CROSS JOIN LATERAL (
        SELECT r.id, r.task_id, r.finished_at
        FROM qa.runs r JOIN qa.plans p ON p.task_id = r.task_id AND p.version = r.plan_version
        JOIN qa.tests t ON t.id = r.test_id
        WHERE r.status = 'finished' AND r.finished_at IS NOT NULL AND r.target->>'environment' = e.environment
          AND p.checks @> jsonb_build_array(jsonb_build_object(
              'scenario_id', v.scenario_id, 'selection', 'required', 'has_test', true))
          AND (t.content IS NULL OR t.scenario_id <> v.scenario_id)
        ORDER BY r.finished_at DESC, r.id DESC LIMIT 1
    ) r ORDER BY e.environment DESC
"""
EXAMPLES = [
    {"text": "Проверь сохранение модели", "environment": "prod"},
    {"text": "После обновления вкладки должна остаться выбранная текстовая модель.", "environment": "prod"},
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
                SELECT scenario_id, title, test_sha, file_sha256, checks, ARRAY({LATEST}) AS latest
                FROM qa.saved_scenarios v ORDER BY scenario_id
            )
            SELECT (SELECT coalesce(max(event_id), 0) FROM qa.events) AS last_event_id,
                   ({COVERAGE}) AS coverage,
                   (SELECT jsonb_build_object('left_run_id', a.id, 'right_run_id', b.id)
                    FROM qa.runs b JOIN qa.runs a ON a.id = b.source_run_id
                    WHERE b.id = %s AND a.status = 'finished' AND b.status = 'finished'
                      AND a.target->>'environment' <> b.target->>'environment') AS comparison,
                   ARRAY(SELECT to_jsonb(v) FROM versions v ORDER BY environment DESC) AS environments,
                   CASE WHEN heartbeat IS NULL OR heartbeat < statement_timestamp() - interval '10 seconds'
                          THEN 'offline'
                        WHEN EXISTS (SELECT FROM qa.runs WHERE status = 'running') THEN 'busy'
                        ELSE 'idle' END AS runner,
                   ARRAY(SELECT to_jsonb(q) - 'created_at' FROM queue q ORDER BY created_at, object_id) AS queue,
                   (SELECT jsonb_build_object('kind', kind, 'object_id', object_id, 'initiator', initiator,
                                              'waiting_for', NULL) FROM stage WHERE state = 'held') AS stage_holder,
                   ARRAY(SELECT to_jsonb(s) FROM saved s) AS saved,
                   access.paid_operations_allowed() AS paid_allowed,
                   date_trunc('day', statement_timestamp(), 'UTC') + interval '24 hours' AS resets_at,
                   to_jsonb(c) - 'reserved_at' - 'remaining' AS chat_reply
            FROM qa.runner, ({CHAT_QUOTA}) c
            LIMIT 1
        """, (os.getenv("QA_COMPARISON_RUN_ID"), participant_id))
    for saved in row["saved"]:
        for item in saved["latest"]:
            item["result"] = verdict.scenario_result(saved["scenario_id"], item.pop("attempts"), finished=True)["result"]
    return Overview(
        last_event_id=row["last_event_id"], environments=[environment_status(env) for env in row["environments"]],
        runner=row["runner"], queue=row["queue"], stage_holder=row["stage_holder"], saved=row["saved"],
        examples=EXAMPLES, comparison=row["comparison"], coverage=row["coverage"],
        limits=None if row["paid_allowed"] is None else {
            key: row[key] for key in ("paid_allowed", "resets_at", "chat_reply")
        } | {"tasks": {"participant_remaining": None, "total_remaining": None}},
    )


EXPLAIN_WINDOW = "10 minutes"
FACTS = f"""
    SELECT r.id, r.task_id, r.status, r.source_run_id, r.conclusion, r.reasons, r.target, r.observations,
           r.finished_at > clock_timestamp() - interval '{EXPLAIN_WINDOW}' AS recent,
           round(extract(epoch FROM r.started_at - r.created_at) * 1000)::bigint AS queue_ms,
           round(extract(epoch FROM r.finished_at - r.started_at) * 1000)::bigint AS execution_ms,
           t.scenario_id, t.content IS NOT NULL AS generated, p.checks, p.blocks_if_missing,
           k.kind, k.mode, k.first_run_id, k.version AS task_version, k.author_id,
           e.status AS explanation, e.reason AS explanation_reason, e.text AS explanation_text
    FROM qa.runs r JOIN qa.tests t ON t.id = r.test_id
    JOIN qa.plans p ON p.task_id = r.task_id AND p.version = r.plan_version
    JOIN qa.tasks k ON k.id = r.task_id LEFT JOIN qa.explanations e ON e.run_id = r.id
    WHERE r.id = %s
"""


async def facts(conn, run_id):
    row = await one(conn, FACTS, (run_id,))
    if not row:
        raise Error("not_found")
    attempts = await many(conn, """
        SELECT id, run_id, scenario_id, number, status, result, started_at, finished_at, duration_ms,
               assertion_id, expected, actual, category, reasons, steps, omission,
               chat_sent, chat_model, chat_response_ms
        FROM qa.attempts WHERE run_id = %s ORDER BY started_at, id
    """, (run_id,))
    results = verdict.results(
        row["checks"], attempts, finished=row["status"] == "finished", blocking=row["blocks_if_missing"],
        present=verdict.available(row["checks"], row["scenario_id"], row["generated"], SCENARIOS),
    )
    return row, attempts, results


def checked_step(attempt):
    if not attempt["assertion_id"]:
        return None
    marker = re.compile(rf"\d+\. {re.escape(attempt['assertion_id'])} ")
    found = [index for index, step in enumerate(attempt["steps"], 1) if marker.match(step)]
    return found[0] if len(found) == 1 else None


def failures(checks, attempts, results):
    causes = {row["scenario_id"]: row["category"] for row in results}
    items = []
    for scenario in verdict.required(checks):
        own = [item for item in attempts if item["scenario_id"] == scenario
               and item["status"] == "finished" and item["result"] != "passed"]
        for attempt in sorted(own, key=lambda item: item["number"]):
            items.append({"scenario_id": scenario, "attempt_id": attempt["id"], "number": attempt["number"],
                          "cause": causes.get(scenario), "step": checked_step(attempt)})
    return items


def human_review(results):
    return any(row["category"] == "unknown" for row in results)


def ineligible(row, attempts):
    if row["kind"] != "text" or row["first_run_id"] != row["id"] or row["source_run_id"]:
        return "not_first_run"
    if row["status"] == "cancelled":
        return "cancelled"
    if row["status"] != "finished":
        return "unfinished"
    if row["conclusion"] not in ("fail", "blocked"):
        return "passed" if row["conclusion"] == "pass" else "stale"
    stale, unconfirmed = verdict.version(row["observations"], row["target"]["commit_sha"])
    if not row["observations"] or stale or unconfirmed or any(
            item["result"] == "stale" or verdict.INTERRUPTED in item["reasons"] or verdict.UNCONFIRMED in item["reasons"]
            for item in attempts):
        return "unreliable"
    required = set(verdict.required(row["checks"]))
    if not any(item["scenario_id"] in required and item["status"] == "finished" and item["result"] == "failed"
               and item["category"] == "assertion" for item in attempts):
        return "no_violation"
    if not row["recent"]:
        return "expired"
    return None


def explanation_state(row, attempts):
    if row["explanation"] == "accepted":
        return "ready", None
    if row["explanation"] == "failed":
        return "failed", row["explanation_reason"]
    if row["explanation"] == "requested" or row["explanation"] == "waiting" and not ineligible(row, attempts):
        return "pending", None
    return "none", None


async def report(conn, run_id):
    row, attempts, results = await facts(conn, run_id)
    unmeasured = None if row["kind"] == "text" and not row["source_run_id"] else 0
    state, reason = explanation_state(row, attempts)
    analysis = {"human_review": human_review(results), "failures": failures(row["checks"], attempts, results),
                "explanation_state": state, "explanation_reason": reason}
    chat = []
    for attempt in attempts:
        del attempt["omission"]
        call = {"attempt_id": attempt["id"], "model": attempt.pop("chat_model"), "sent": attempt.pop("chat_sent"),
                "response_ms": attempt.pop("chat_response_ms"), "cost_usd": None}
        if attempt["scenario_id"] == "chat-reply" and attempt["status"] != "running":
            chat.append(call)
    files = await many(conn, """
        SELECT id, run_id, attempt_id, kind, title, size_bytes, sha256, created_at, available_at, expires_at, status, reason,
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
    text = row["explanation_text"] if state == "ready" else None
    return Report(
        run_id=run_id, heal=await heal(conn, row["task_id"], run_id), attempts=attempts, results=results, files=files,
        explanation=REDACTED if text and unsafe(text) else text, analysis=analysis,
        usage={"calls": calls, "cost_usd": None if None in costs else sum(costs),
               "chat": chat if row["scenario_id"] == "chat-reply" else None},
        timing={"queue_ms": row["queue_ms"], "generation_ms": unmeasured, "execution_ms": row["execution_ms"],
                "human_wait_ms": unmeasured},
    )


PUBLICATION_SOURCE = """
    FROM qa.runs r JOIN qa.tasks k ON k.id = r.task_id JOIN qa.tests t ON t.id = r.test_id
    JOIN qa.plans p ON p.task_id = t.task_id AND p.version = t.plan_version
    LEFT JOIN qa.verifications v ON v.task_id = t.task_id AND v.plan_version = t.plan_version
                                AND v.file_sha256 = t.file_sha256
"""
PUBLISHABLE = """
    r.status = 'finished' AND k.kind = 'text' AND k.status = 'ready' AND k.test_id = t.id AND t.content IS NOT NULL
    AND t.status = 'verified' AND t.structure_ok AND t.review_ok AND v.structure_ok AND v.review_ok
    AND p.status = 'approved' AND r.file_sha256 = t.file_sha256
"""
PREVIEW_FIELDS = ("run_id", "base_sha", "file_sha256", "path", "diff_sha256", "diff", "commit_sha", "commit_message",
                  "pr_title", "pr_body", "existing_url")
CHANGE_FIELDS = ("diff_sha256", "diff", "commit_sha", "commit_message", "pr_title", "pr_body")
PUBLICATIONS = """
    SELECT b.id, b.version, b.task_id, b.run_id,
           jsonb_build_object('id', b.initiator_id, 'display_name', b.initiator_name) AS initiator,
           b.created_at, b.updated_at, b.status, b.branch, v.report_url, b.pr_url, b.pr_status, b.ci_status,
           b.reason, to_jsonb(v) AS preview
    FROM qa.publications b JOIN qa.previews v ON v.id = b.preview_id
"""


async def publishable(conn, run_id):
    row = await one(conn, f"SELECT coalesce(({PUBLISHABLE}), false) AS allowed {PUBLICATION_SOURCE} WHERE r.id = %s",
                    (run_id,))
    if not row:
        raise Error("not_found")
    if not row["allowed"]:
        raise Error("decision_not_allowed")


async def current_preview(conn, run_id):
    row = await one(conn, """
        SELECT v.* FROM qa.previews v JOIN qa.catalog c ON c.catalog_sha = v.base_sha WHERE v.run_id = %s
    """, (run_id,))
    if not row:
        raise Error("preview_pending")
    if row["status"] == "withheld":
        raise Error("file_withheld")
    if row["status"] == "ready" and (published := await one(conn, """
        SELECT pr_url FROM qa.publications WHERE file_sha256 = %s AND status = 'opened' ORDER BY created_at, id LIMIT 1
    """, (row["file_sha256"],))):
        row |= dict.fromkeys(CHANGE_FIELDS) | {"status": "exists", "existing_url": published["pr_url"]}
    texts = [row[key] for key in ("diff", "commit_message", "pr_title", "pr_body", "existing_url") if row[key]]
    try:
        for text in texts:
            files.scan(text.encode())
    except files.Refused:
        raise Error("file_withheld") from None
    if row["diff"] is not None and files.digest(row["diff"].encode()) != row["diff_sha256"]:
        raise Error("file_withheld")
    return row


async def preview(conn, run_id):
    await publishable(conn, run_id)
    row = await current_preview(conn, run_id)
    return Preview(**{key: row[key] for key in PREVIEW_FIELDS})


def public_publication(row):
    row["preview"] = {key: row["preview"][key] for key in PREVIEW_FIELDS}
    return Publication(**row)


async def publication(conn, publication_id):
    row = await one(conn, PUBLICATIONS + " WHERE b.id = %s", (publication_id,))
    if not row:
        raise Error("not_found")
    return public_publication(row)


async def publications(conn, task_id):
    rows = await many(conn, PUBLICATIONS + " WHERE b.task_id = %s ORDER BY b.created_at, b.id", (task_id,))
    return [public_publication(row) for row in rows]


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
