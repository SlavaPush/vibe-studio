import secrets
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from . import attempt, files, registry, results, verdict
from .catalog import SCENARIOS

RUN = """
    SELECT r.*, t.scenario_id AS selected, t.content AS generated_content, t.path AS generated_path,
           t.content IS NOT NULL AND t.research_id IS NULL AS by_agent, p.checks, p.blocks_if_missing, (
               SELECT jsonb_object_agg(s.scenario_id, s.file_sha256) FROM qa.tests s
               WHERE s.task_id = r.task_id AND s.plan_version = r.plan_version
           ) || jsonb_build_object(t.scenario_id, r.file_sha256) AS hashes
    FROM qa.runs r JOIN qa.tests t ON t.id = r.test_id
    JOIN qa.plans p ON p.task_id = r.task_id AND p.version = r.plan_version
"""


class LostLease(Exception):
    pass


@dataclass(frozen=True)
class Work:
    lease: registry.Lease
    target: dict
    test_sha: str
    scenario: str
    remaining: list[str]
    generated: dict | None = None


def event(conn, run, detail, *, attempt=None, status=None, kind="run_changed"):
    conn.execute("SELECT qa.append_event(%s, %s, %s, %s, NULL, %s)", (
        run["task_id"], "attempt_changed" if attempt else kind, attempt or run["id"],
        status or run["status"], detail,
    ))


def release(conn, run):
    if run["target"]["environment"] == "stage":
        conn.execute("SELECT environments.release_stage(%s)", (run["id"],))


def end_attempt(conn, run, result, reasons, data=None):
    status = "finished" if result else "cancelled"
    details = (data or {}).get("details", {})
    category = details.get("category")
    if result in ("stale", "blocked"):
        category = "test" if details.get("omission") == "skipped" else "environment"
    elif result == "failed" and not category:
        category = "unknown"
    row = conn.execute("""
        UPDATE qa.attempts SET status = %s, result = %s, reasons = %s,
               category = %s, assertion_id = %s, expected = %s, actual = %s, steps = %s, omission = %s,
               chat_sent = %s, chat_model = %s, chat_response_ms = %s,
               finished_at = clock_timestamp(), lease_until = NULL
        WHERE run_id = %s AND status = 'running'
        RETURNING id, scenario_id, number, status, result, category, assertion_id, reasons, omission
    """, (status, result, reasons, category, details.get("assertion_id"), details.get("expected"),
          details.get("actual"), details.get("steps", []), details.get("omission"),
          details.get("chat_sent"), details.get("chat_model"), details.get("chat_response_ms"), run["id"])).fetchone()
    if row:
        event(conn, run, result or reasons[0], attempt=row["id"], status=status)
        if data:
            results.save(conn, data.get("files", []))
        elif result or (attempt.ATTEMPTS / row["id"]).is_dir():
            results.save(conn, [{"attempt_id": row["id"], "kind": "attempt", "artifact": None, "title": None,
                                 "size_bytes": None, "sha256": None, "source_sha256": None, "reason": "missing"}])
    return row


def finish(conn, run, conclusion, reasons):
    release(conn, run)
    status = "finished" if conclusion else "cancelled"
    conn.execute("""
        UPDATE qa.runs SET status = %s, version = version + 1, finished_at = clock_timestamp(), conclusion = %s,
               reasons = reasons || ARRAY(
                   SELECT item FROM unnest(%s::text[]) WITH ORDINALITY AS added(item, n)
                   WHERE item <> ALL(reasons) ORDER BY n
               ) WHERE id = %s
    """, (status, conclusion, verdict.union(reasons), run["id"]))
    event(conn, run, conclusion or reasons[0], status=status)


def attempts_of(conn, run_id):
    return conn.execute("""
        SELECT id, scenario_id, number, status, result, category, assertion_id, reasons, omission
        FROM qa.attempts WHERE run_id = %s ORDER BY started_at, id
    """, (run_id,)).fetchall()


def conclude(conn, run):
    plan = conn.execute("""
        SELECT p.checks, p.blocks_if_missing, t.scenario_id AS selected, t.content IS NOT NULL AS generated
        FROM qa.runs r JOIN qa.tests t ON t.id = r.test_id
        JOIN qa.plans p ON p.task_id = r.task_id AND p.version = r.plan_version WHERE r.id = %s
    """, (run["id"],)).fetchone()
    return verdict.conclude(
        plan["checks"], attempts_of(conn, run["id"]),
        present=verdict.available(plan["checks"], plan["selected"], plan["generated"], SCENARIOS),
        blocking=plan["blocks_if_missing"], observations=run["observations"], expected=run["target"]["commit_sha"],
    )


def cancellation(conn, run):
    row = conn.execute("""
        SELECT c.reason, s.state, s.suspension_seq, s.is_test
        FROM qa.profiles p
        LEFT JOIN LATERAL access.account_status(p.account_id) s ON true
        LEFT JOIN qa.cancellations c ON c.run_id = %s WHERE p.id = %s
    """, (run["id"], run["initiator_id"])).fetchone()
    if row["reason"]:
        return row["reason"]
    if row["state"] == "active" and not row["is_test"] and row["suspension_seq"] == run["suspension_seq"]:
        return None
    reason = "access_suspended" if row["state"] in ("active", "suspended") else "access_revoked"
    conn.execute("INSERT INTO qa.cancellations (run_id, reason) VALUES (%s, %s)", (run["id"], reason))
    conn.execute("UPDATE qa.runs SET version = version + 1 WHERE id = %s", (run["id"],))
    event(conn, run, reason, kind="cancel_requested")
    return reason


def check_pending(conn, *, recovering=False):
    with conn.transaction():
        runs = conn.execute("""
            SELECT * FROM qa.runs WHERE status IN ('queued', 'waiting_environment', 'running')
            ORDER BY created_at, id FOR UPDATE
        """).fetchall()
        for run in runs:
            reason = cancellation(conn, run)
            if run["status"] == "running":
                if not recovering:
                    continue
                if reason:
                    end_attempt(conn, run, None, [reason])
                    finish(conn, run, None, [reason])
                else:
                    end_attempt(conn, run, "blocked", [verdict.INTERRUPTED])
                    finish(conn, run, *conclude(conn, run))
            elif reason:
                finish(conn, run, None, [reason])
        if recovering:
            conn.execute("""
                SELECT environments.release_stage(s.object_id) FROM environments.stage_queue() s
                WHERE s.kind = 'run' AND NOT EXISTS (
                    SELECT FROM qa.runs r WHERE r.id = s.object_id AND r.status = 'waiting_environment'
                      AND s.state = 'waiting'
                )
            """)


def cancel_cleaned(conn, work):
    with conn.transaction():
        run = conn.execute("""
            SELECT r.* FROM qa.runs r JOIN qa.attempts a ON a.run_id = r.id
            WHERE r.status = 'running' AND a.status = 'running' AND a.id = %s AND a.lease_no = %s
            FOR UPDATE OF r
        """, (work.lease.attempt_id, work.lease.number)).fetchone()
        if run and (reason := cancellation(conn, run)):
            end_attempt(conn, run, None, [reason])
            finish(conn, run, None, [reason])
            return True
        return False


def start_attempt(conn, run, scenarios, number=1):
    scenario, *remaining = scenarios
    attempt_id = "att_" + secrets.token_hex(12)
    row = conn.execute("""
        INSERT INTO qa.attempts (id, run_id, scenario_id, number)
        VALUES (%s, %s, %s, %s) RETURNING lease_no
    """, (attempt_id, run["id"], scenario, number)).fetchone()
    event(conn, run, f"Начат {scenario}." if number == 1 else f"Начата повторная попытка {scenario}.",
          attempt=attempt_id, status="running")
    lease = registry.Lease(run["id"], attempt_id, row["lease_no"], run["image"],
                           run["hashes"].get(scenario))
    generated = None
    if scenario == run["selected"] and run["generated_content"] is not None:
        generated = {"path": run["generated_path"], "content": bytes(run["generated_content"])}
    return Work(lease, run["target"], run["test_sha"], scenario, remaining, generated)


def scenarios_for(run):
    present = verdict.available(run["checks"], run["selected"], run["generated_content"] is not None, SCENARIOS)
    scenarios, missing = [], []
    for scenario in verdict.required(run["checks"]):
        (scenarios if scenario in present else missing).append(scenario)
    blocking = [scenario for scenario in missing if scenario in run["blocks_if_missing"]]
    if run["selected"] not in scenarios or "smoke" not in scenarios or blocking:
        return None, missing
    return scenarios, missing


def claim(conn):
    with conn.transaction():
        rows = conn.execute(RUN + """
            WHERE r.status IN ('queued', 'waiting_environment')
              AND (r.status = 'queued' OR NOT EXISTS (SELECT FROM environments.stage_queue() WHERE state = 'held'))
            ORDER BY r.created_at, r.id FOR UPDATE OF r SKIP LOCKED
        """).fetchall()
        for run in rows:
            if reason := cancellation(conn, run):
                finish(conn, run, None, [reason])
                continue
            if run["target"]["environment"] == "stage":
                taken = conn.execute("SELECT environments.take_stage(%s, %s) AS taken",
                                     (run["id"], run["initiator_name"])).fetchone()["taken"]
                if not taken:
                    if run["status"] == "queued":
                        conn.execute("""
                            UPDATE qa.runs SET status = 'waiting_environment', version = version + 1 WHERE id = %s
                        """, (run["id"],))
                        event(conn, run, "Ожидание доступа к stage.", status="waiting_environment")
                    continue
            conn.execute("""
                UPDATE qa.runs SET status = 'running', version = version + 1, started_at = clock_timestamp()
                WHERE id = %s
            """, (run["id"],))
            event(conn, run, "Начат запуск.", status="running")
            scenarios, missing = scenarios_for(run)
            if scenarios is None:
                finish(conn, run, *conclude(conn, run))
                continue
            if missing:
                skipped = [f"Нет теста, проверка не обязательна: {scenario}." for scenario in missing]
                conn.execute("UPDATE qa.runs SET reasons = reasons || %s::text[] WHERE id = %s", (skipped, run["id"]))
                event(conn, run, " ".join(skipped), status="running")
            return start_attempt(conn, run, scenarios)


def renew_stage(conn, work):
    return work.target["environment"] != "stage" or conn.execute(
        "SELECT environments.renew_stage(%s) AS renewed", (work.lease.run_id,)
    ).fetchone()["renewed"]


def renew(conn, work):
    with conn.transaction():
        if not work.lease.lock(conn) or not renew_stage(conn, work):
            return False
        conn.execute("""
            UPDATE qa.attempts SET lease_until = clock_timestamp() + interval '15 seconds' WHERE lease_no = %s
        """, (work.lease.number,))
        return True


def summary(data, observations, stopping, expected):
    result = data["result"]
    reasons = list(data.get("problems", []))
    if data.get("registry_changed"):
        reasons.append(verdict.REGISTRY_CHANGED)
    if data.get("unavailable"):
        reasons.append(verdict.UNAVAILABLE)
    stale, unconfirmed = verdict.version(observations + data.get("reported_versions", []), expected)
    if stale:
        result = "stale"
        reasons.extend(stale)
    elif result == "stale" and not data.get("registry_changed"):
        reasons.append(verdict.COMMIT_CHANGED)
    if unconfirmed or not data["versions"] and result != "stale" and not stopping:
        reasons.append(verdict.UNCONFIRMED)
        if result != "stale":
            result = "blocked"
    if data["cleanup_errors"]:
        reasons.append("Потребовалась повторная очистка ресурсов.")
    if any(item["result"] == "failed" for item in data["reasons"]):
        reasons.append("Тест не пройден.")
    if stopping:
        if result != "stale":
            result = "blocked"
        reasons.append(verdict.INTERRUPTED)
    if result == "blocked" and not reasons:
        reasons.append("Не удалось подтвердить результат попытки.")
    return result, reasons


def identify_assertion(data):
    details = data.get("details") or {}
    line = details.get("line") if details.get("category") == "assertion" else None
    return data | {"details": details | {"assertion_id": f"L{line}" if line else None}}


def complete(conn, work, data, *, stopping=False):
    with conn.transaction():
        if not work.lease.lock(conn) or not renew_stage(conn, work):
            raise LostLease
        run = conn.execute(RUN + " WHERE r.id = %s", (work.lease.run_id,)).fetchone()
        if reason := cancellation(conn, run):
            end_attempt(conn, run, None, [reason])
            finish(conn, run, None, [reason])
            return None
        if run["by_agent"] and work.scenario == run["selected"]:
            data = identify_assertion(data)
        observations = run["observations"] + files.observations(data)
        result, reasons = summary(data, observations, stopping, run["target"]["commit_sha"])
        image = (data["image"] or {}).get("id")
        conn.execute("""
            UPDATE qa.runs SET observations = %s, image = coalesce(image, %s),
                   playwright = coalesce(playwright, %s), chromium = coalesce(chromium, %s) WHERE id = %s
        """, (Jsonb(observations), image, data["playwright"], data["chromium"], run["id"]))
        run["observations"], run["image"] = observations, run["image"] or image
        current = end_attempt(conn, run, result, reasons, data)
        if not stopping:
            if verdict.retry_allowed(work.scenario, current):
                return start_attempt(conn, run, [work.scenario, *work.remaining], number=2)
            if work.remaining and not verdict.stops(current):
                return start_attempt(conn, run, work.remaining)
        finish(conn, run, *conclude(conn, run))
    return None
