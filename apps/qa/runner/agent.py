import difflib
import hashlib
import json
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from pathlib import Path

import psycopg

from . import attempt, files, generate, registry, review, sandbox, verdict
from .checks import Blocked, DATA, make_opener, read_report, read_version, wake
from .research import Cancelled, Finished, Lost, STAGE_POLL, cancellation, one, rows, scalar
from .review import safe

AGENTS = DATA / "agents"
KINDS = ("planner", "generator", "healer")
STEPS = {"planner": "research", "generator": "generate"}
FAILURES = {"failed": "agent_failed", "timeout": "agent_timeout", "interrupted": "agent_interrupted",
            "provider_error": "model_unavailable"}
REPLAN = "Версия среды изменилась после подтверждения плана. Нужен новый план и подтверждение."
MODELS = {"anthropic": "claude-sonnet-5-6", "openai": "gpt-6.2-sol"}
TIME_LIMIT = 900
TEXT_LIMIT = 64 * 1024
SUMMARY_LIMIT = 2000
ERROR_LIMIT = 8000
CRITERION = ("id", "requirement", "precondition", "action", "expected", "scope")
RESULTS = ("done", "unchanged", "failed", "provider_error")
ACCESS_LOST = "доступ автора остановлен или отозван"


@dataclass
class AgentRun:
    id: str
    task_id: str
    kind: str
    lease_no: int
    target: dict
    test_sha: str
    request: int | None
    input: dict
    directory: Path = field(init=False)
    held: bool = False
    replan: bool = False
    run_id: str | None = None
    provider: str = "anthropic"
    fallback: "AgentRun | None" = None

    def __post_init__(self):
        self.directory = AGENTS / self.id

    def lock(self, conn) -> bool:
        return conn.execute("""
            SELECT 1 FROM qa.agent_runs a JOIN qa.tasks t ON t.id = a.task_id
            WHERE a.id = %s AND a.lease_no = %s AND a.status IN ('waiting', 'running')
              AND a.lease_until > clock_timestamp() AND t.plan_version = a.plan_version
              AND CASE a.kind WHEN 'healer' THEN t.status = 'ready'
                              WHEN 'planner' THEN t.status = 'generating' AND t.step = 'research'
                              ELSE t.status = 'generating' AND t.step = 'generate' END
            FOR UPDATE OF a
        """, (self.id, self.lease_no)).fetchone() is not None

    def check(self, conn) -> None:
        if not self.lock(conn):
            raise Blocked("аренда запуска агента отозвана или истекла")


def event(conn, kind: str, task_id: str, ident: str, status: str, detail: str) -> None:
    conn.execute("SELECT qa.append_event(%s, %s, %s, %s, NULL, %s)", (task_id, kind, ident, status, detail))
    if kind == "agent_changed":
        conn.execute("""
            SELECT qa.append_event(task_id, 'report_updated', run_id, NULL, NULL, 'Изменилось состояние healer.')
            FROM qa.agent_runs WHERE id = %s AND run_id IS NOT NULL
        """, (ident,))


def next_step(conn, task_id: str, step: str, detail: str, test_id: str | None = None) -> None:
    conn.execute("""
        UPDATE qa.tasks SET step = %s, test_id = %s, version = version + 1, updated_at = clock_timestamp() WHERE id = %s
    """, (step, test_id, task_id))
    event(conn, "task_changed", task_id, task_id, "generating", detail)


def fail_task(conn, task_id: str, reason: str) -> None:
    conn.execute("""
        UPDATE qa.tasks SET status = 'failed', reason = %s, version = version + 1, updated_at = clock_timestamp()
        WHERE id = %s
    """, (reason, task_id))
    event(conn, "task_changed", task_id, task_id, "failed", reason)


def replan_task(conn, task_id: str) -> None:
    version = scalar(conn, """
        UPDATE qa.plans p SET status = 'superseded' FROM qa.tasks t
        WHERE t.id = %s AND p.task_id = t.id AND p.version = t.plan_version RETURNING p.version
    """, (task_id,))
    event(conn, "plan_changed", task_id, f"{task_id}/{version}", "superseded", REPLAN)
    conn.execute("""
        UPDATE qa.tasks SET status = 'planning', step = 'plan', plan_version = NULL, test_id = NULL, reason = NULL,
               question = NULL, version = version + 1, updated_at = clock_timestamp() WHERE id = %s
    """, (task_id,))
    event(conn, "task_changed", task_id, task_id, "planning", REPLAN)


def paid(conn) -> bool:
    return scalar(conn, "SELECT access.paid_operations_allowed()")


def author_active(conn, task_id: str) -> bool:
    return scalar(conn, """
        SELECT coalesce(s.state = 'active' AND NOT s.is_test AND s.suspension_seq = t.suspension_seq, false)
        FROM qa.tasks t JOIN qa.profiles p ON p.id = t.author_id
        LEFT JOIN LATERAL access.account_status(p.account_id) s ON true WHERE t.id = %s
    """, (task_id,))


def describe_failure(conn, run_id: str, scenario: str) -> str:
    parts = []
    for ident, number, category, line, expected, actual, reasons in rows(conn, """
        SELECT id, number, category, assertion_id, expected, actual, reasons FROM qa.attempts
        WHERE run_id = %s AND scenario_id = %s AND status = 'finished' AND result <> 'passed' ORDER BY number
    """, (run_id, scenario)):
        parts.append(f"Попытка {number}. Категория ошибки: {category}. {' '.join(reasons)}")
        parts.extend(f"{name}: {value}" for name, value in (
            ("Строка с нарушенным expect", line), ("Ожидалось", expected), ("Получено", actual)) if value)
        try:
            report = read_report(attempt.ATTEMPTS / ident / "results" / "report.json", require_version=False)
            parts.extend(failure["error"] for failure in report["failures"])
        except Blocked:
            parts.append("Отчёт Playwright недоступен.")
    return safe("\n".join(parts), ERROR_LIMIT)


def build_input(conn, task: dict, plan: dict, kind: str, run_id: str | None, extra: dict) -> dict:
    value = {
        "kind": kind, "data": plan["data"],
        "criteria": [{key: item[key] for key in CRITERION if key in item} for item in plan["criteria"]],
    }
    if kind == "planner":
        return value
    planned = one(conn, """
        SELECT plan_md FROM qa.agent_runs WHERE task_id = %s AND plan_version = %s AND kind = 'planner'
          AND outcome = 'done' ORDER BY created_at DESC, id LIMIT 1
    """, (task["id"], task["plan_version"]))
    if planned is None:
        raise Blocked("у редакции нет плана теста")
    value["plan_md"] = planned["plan_md"]
    if kind == "generator":
        try:
            value["file"] = f"tests/{generate.task_scenario(plan, task['id'])}{generate.SUFFIX}"
        except generate.Rejected as error:
            raise Blocked(str(error)) from None
        rejected = one(conn, """
            SELECT review_reason FROM qa.tests WHERE task_id = %s AND plan_version = %s AND status = 'rejected'
            ORDER BY checked_at DESC, id LIMIT 1
        """, (task["id"], task["plan_version"]))
        if rejected:
            value["rejection"] = rejected["review_reason"]
        return value
    source = one(conn, """
        SELECT t.path, t.content FROM qa.runs r JOIN qa.tests t ON t.id = r.test_id
        WHERE r.id = %s AND r.task_id = %s AND r.plan_version = %s AND r.status = 'finished'
    """, (run_id, task["id"], task["plan_version"]))
    if source is None or source["content"] is None:
        raise Blocked("нет завершённого запуска с созданным тестом")
    if not extra.get("error"):
        raise Blocked("для healer нужно описание ошибки")
    return value | {"file": source["path"], "test": bytes(source["content"]).decode(), "error": extra["error"]}


def begin(conn, task_id: str, kind: str, run_id: str | None = None, extra: dict | None = None) -> AgentRun:
    registry.check_role(conn)
    if kind not in KINDS or (kind == "healer") != (run_id is not None):
        raise Blocked("идентификатор запуска нужен только для healer")
    if not sandbox.GATEWAY:
        raise Blocked("не задана переменная QA_GATEWAY")
    if not paid(conn):
        raise Blocked("платные операции остановлены")
    with conn.transaction():
        task = one(conn, """
            SELECT id, author_name, kind, mode, status, step, plan_version FROM qa.tasks WHERE id = %s FOR UPDATE
        """, (task_id,))
        ready = task is not None and (
            task["status"] == "ready" if kind == "healer"
            else (task["status"], task["step"]) == ("generating", STEPS[kind]))
        if not ready or task["kind"] != "text":
            raise Blocked("задача не ожидает запуска агента")
        if task["mode"] != "live":
            raise Blocked("задача создана в режиме mock, платный агент не запускается")
        cancelled = not author_active(conn, task_id) if kind == "healer" else cancellation(conn, task_id)
    if cancelled:
        raise Blocked("задача отменена или доступ автора остановлен")
    ident = "agr_" + secrets.token_hex(12)
    with conn.transaction():
        plan = one(conn, """
            SELECT status, target, test_sha, criteria, checks, data FROM qa.plans WHERE task_id = %s AND version = %s
        """, (task_id, task["plan_version"]))
        if plan is None or plan["status"] != "approved":
            raise Blocked("план задачи не подтверждён")
        target = plan["target"]
        attempt.validate(target, "smoke", 0, plan["test_sha"])
        value = build_input(conn, task, plan, kind, run_id, extra or {})
        try:
            with conn.transaction():
                lease_no = one(conn, """
                    INSERT INTO qa.agent_runs (id, task_id, plan_version, run_id, kind, provider, model)
                    VALUES (%s, %s, %s, %s, %s, 'anthropic', %s) RETURNING lease_no
                """, (ident, task_id, task["plan_version"], run_id, kind, MODELS["anthropic"]))["lease_no"]
                request = None
                if target["environment"] == "stage":
                    request = scalar(conn, "SELECT environments.request_research(%s, %s)", (task_id, task["author_name"]))
                    conn.execute("UPDATE qa.agent_runs SET stage_request = %s WHERE id = %s", (request, ident))
                event(conn, "agent_changed", task_id, ident, "waiting",
                      f"{kind}: ожидание доступа к stage." if request is not None else f"{kind}: ожидание браузера.")
        except (psycopg.errors.UniqueViolation, psycopg.errors.ObjectInUse):
            raise Blocked("у задачи уже есть запуск healer, незавершённый запуск агента или исследование") from None
    return AgentRun(ident, task_id, kind, lease_no, target, plan["test_sha"], request, value, run_id=run_id)


def decline(conn, task_id: str, run_id: str, reason: str) -> None:
    ident = "agr_" + secrets.token_hex(12)
    with conn.transaction():
        conn.execute("""
            INSERT INTO qa.agent_runs (id, task_id, plan_version, run_id, kind, provider, model)
            SELECT %s, id, plan_version, %s, 'healer', 'anthropic', %s FROM qa.tasks WHERE id = %s
        """, (ident, run_id, MODELS["anthropic"], task_id))
        outcome = "failed" if author_active(conn, task_id) else "interrupted"
        close(conn, ident, "finished", outcome, safe(reason, 300), {})
        event(conn, "agent_changed", task_id, ident, "finished", f"healer: {outcome}.")


def renew(conn, run: AgentRun, take: bool = True) -> bool:
    with conn.transaction():
        if run.kind == "healer":
            reason = None
            if not author_active(conn, run.task_id):
                raise Finished("interrupted", ACCESS_LOST)
        else:
            reason = cancellation(conn, run.task_id)
        if reason is None:
            if not run.lock(conn) or run.held and not scalar(
                    conn, "SELECT environments.renew_research(%s)", (run.request,)):
                raise Lost
            conn.execute("UPDATE qa.agent_runs SET lease_until = clock_timestamp() + interval '15 seconds' WHERE id = %s",
                         (run.id,))
            if take and run.request is not None and not run.held:
                run.held = scalar(conn, "SELECT environments.take_research(%s)", (run.request,))
    if reason:
        raise Cancelled(reason)
    return run.request is None or run.held


def check_environment(conn, run: AgentRun, tick) -> None:
    environment = sandbox.ENVIRONMENTS[run.target["environment"]]
    current, url = registry.current(conn, run.target["environment"])
    if current != run.target:
        run.replan = True
        raise Finished("failed", "запись среды в реестре изменилась после подтверждения плана")
    if url != f"https://{environment.host}":
        raise Finished("failed", "адрес реестра не соответствует настроенной среде")
    opener = make_opener(sandbox.ROOT_CA)
    if not wake(opener, url, tick):
        raise Finished("failed", verdict.UNAVAILABLE)
    version = read_version(opener, f"{url}/api/version", "before")
    if version.get("commit") != run.target["commit_sha"]:
        raise Finished("failed", "commit среды не прочитан или не равен SHA подтверждённого плана")


def read_result(path: Path, run: AgentRun, users: list[dict]) -> dict:
    try:
        result = files.decode(path.read_bytes().strip().rsplit(b"\n", 1)[-1])
    except files.Refused:
        raise Finished("failed", "контейнер агента завершился без результата") from None
    if not isinstance(result, dict) or result.get("outcome") not in RESULTS:
        raise Finished("failed", "контейнер агента вернул неверный результат")
    text = {"planner": "plan_md", "generator": "test", "healer": "test"}[run.kind]
    values = [result.get(key) for key in (text, "summary", "reason") if result.get(key) is not None]
    if not all(isinstance(value, str) for value in values):
        raise Finished("failed", "контейнер агента вернул неверный результат")
    if files.contains_credentials("\n".join(values).encode(), users):
        raise Finished("failed", "в результате агента найдены данные входа")
    if result["outcome"] == "done":
        value = (result.get(text) or "").encode()
        if not 1 <= len(value) <= TEXT_LIMIT:
            raise Finished("failed", "результат агента пуст или больше 64 КиБ")
        try:
            if run.kind != "healer":
                files.scan(value)
        except files.Refused:
            raise Finished("failed", "результат агента не прошёл проверку безопасности") from None
    return result


def describe(run: AgentRun, result: dict) -> dict:
    turns = result.get("turns")
    values = {"turns": turns if type(turns) is int and turns >= 0 else None, "plan_md": None, "diff": None, "summary": None}
    if run.kind == "planner" and result["outcome"] == "done":
        values["plan_md"] = result["plan_md"]
    if run.kind != "planner" and result["outcome"] == "done":
        values["test"] = result["test"]
    if run.kind == "healer" and result["outcome"] in ("done", "unchanged"):
        values["summary"] = safe(result.get("summary") or "", SUMMARY_LIMIT)
    if run.kind == "healer" and result["outcome"] == "done":
        diff = "".join(difflib.unified_diff(
            run.input["test"].splitlines(True), result["test"].splitlines(True), run.input["file"], run.input["file"]))
        if not 1 <= len(diff.encode()) <= TEXT_LIMIT:
            raise Finished("failed", "исправление пусто или больше 64 КиБ")
        values["diff"] = diff
    return values


def heal_rejection(run: AgentRun, content: str) -> str | None:
    reason, after = review.inspect(run.id, run.test_sha, content.encode())
    if reason:
        return reason
    before = review.inspect(run.id, run.test_sha, run.input["test"].encode())[1]
    if type(before) is not int or type(after) is not int:
        raise Blocked("проверка файла не вернула число вызовов expect")
    return f"Число вызовов expect уменьшилось с {before} до {after}." if after < before else None


def check_heal(run: AgentRun, content: str, tick) -> str | None:
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(heal_rejection, run, content)
        while wait([future], timeout=1).not_done:
            tick()
        return future.result()


def close(conn, ident: str, status: str, outcome: str | None, reason: str | None, values: dict) -> None:
    conn.execute("""
        UPDATE qa.agent_runs SET status = %s, outcome = %s, reason = %s, finished_at = clock_timestamp(),
               turns = %s, plan_md = %s, diff = %s, summary = %s, test_id = %s, next_run_id = %s,
               lease_until = NULL, token_sha256 = NULL,
               cost_usd = (SELECT CASE WHEN count(*) = count(c.cost_usd) THEN coalesce(sum(c.cost_usd), 0) END
                           FROM qa.model_calls c WHERE c.agent_run_id = %s)
        WHERE id = %s
    """, (status, outcome, reason,
          *(values.get(key) for key in ("turns", "plan_md", "diff", "summary", "test_id", "next_run_id")), ident, ident))


def save_test(conn, run: AgentRun, content: bytes) -> str:
    test_id = "tst_" + secrets.token_hex(16)
    conn.execute("""
        INSERT INTO qa.tests (id, task_id, plan_version, scenario_id, status, path, file_sha256, assertions, content)
        SELECT %s, id, plan_version, %s, 'generated', %s, %s, '[]', %s FROM qa.tasks WHERE id = %s
    """, (test_id, Path(run.input["file"]).name.removesuffix(generate.SUFFIX), run.input["file"],
          files.digest(content), content, run.task_id))
    event(conn, "test_changed", run.task_id, test_id, "generated", "Файл теста создан агентом.")
    return test_id


def save_heal(conn, run: AgentRun, content: bytes) -> dict:
    test_id, run_id = save_test(conn, run, content), "run_" + secrets.token_hex(16)
    review.decide(conn, run.task_id, test_id, files.digest(content), None)
    event(conn, "test_changed", run.task_id, test_id, "verified", "Исправленный файл теста прошёл проверку.")
    conn.execute("""
        INSERT INTO qa.runs (id, task_id, test_id, plan_version, source_run_id, initiator_id, initiator_name,
                             suspension_seq, target, test_sha, file_sha256, image, playwright, chromium)
        SELECT %s, t.id, x.id, x.plan_version, r.id, t.author_id, t.author_name, t.suspension_seq, r.target, r.test_sha,
               x.file_sha256, r.image, r.playwright, r.chromium
        FROM qa.tasks t JOIN qa.runs r ON r.id = %s AND r.task_id = t.id
        JOIN qa.tests x ON x.id = %s AND x.task_id = t.id AND x.status = 'verified' WHERE t.id = %s
    """, (run_id, run.run_id, test_id, run.task_id))
    conn.execute("""
        UPDATE qa.tasks SET test_id = %s, version = version + 1, updated_at = clock_timestamp() WHERE id = %s
    """, (test_id, run.task_id))
    event(conn, "run_created", run.task_id, run_id, "queued", "Запуск исправленного теста от имени автора.")
    event(conn, "task_changed", run.task_id, run.task_id, "ready", "Тест исправлен, создан новый запуск.")
    return {"test_id": test_id, "next_run_id": run_id}


def settle(conn, run: AgentRun, outcome: str, test_id: str | None) -> None:
    if outcome != "done":
        if run.replan:
            replan_task(conn, run.task_id)
        else:
            fail_task(conn, run.task_id, FAILURES.get(outcome, "agent_failed"))
    elif run.kind == "planner":
        next_step(conn, run.task_id, "generate", "План теста составлен, создаётся файл теста.")
    else:
        next_step(conn, run.task_id, "verify", "Файл теста создан, начата проверка.", test_id)


def bad_request(conn, run: AgentRun) -> bool:
    call = one(conn, """
        SELECT reason, detail FROM qa.model_calls WHERE agent_run_id = %s ORDER BY id DESC LIMIT 1
    """, (run.id,))
    return call is not None and call["reason"] == "request_rejected" and not call["detail"].startswith("HTTP 404")


def begin_fallback(conn, run: AgentRun) -> AgentRun:
    ident = "agr_" + secrets.token_hex(12)
    lease_no = scalar(conn, """
        INSERT INTO qa.agent_runs (id, task_id, plan_version, run_id, kind, provider, model, fallback_of)
        SELECT %s, task_id, plan_version, run_id, kind, 'openai', %s, id FROM qa.agent_runs WHERE id = %s
        RETURNING lease_no
    """, (ident, MODELS["openai"], run.id))
    conn.execute("UPDATE qa.agent_runs SET stage_request = %s WHERE id = %s", (run.request, ident))
    event(conn, "agent_changed", run.task_id, ident, "waiting", f"{run.kind}: шаг выполняет резервный агент.")
    return replace(run, id=ident, lease_no=lease_no, provider="openai")


def finish(conn, run: AgentRun, outcome: str, reason: str | None, values: dict) -> tuple[bool, str, str | None, str | None]:
    status = "finished"
    with conn.transaction():
        cancelled = None if run.kind == "healer" else cancellation(conn, run.task_id)
        if cancelled:
            status, outcome, reason, values = "cancelled", None, cancelled, {"turns": values.get("turns")}
            permitted = bool(rows(conn, """
                SELECT 1 FROM qa.agent_runs WHERE id = %s AND lease_no = %s AND status IN ('waiting', 'running') FOR UPDATE
            """, (run.id, run.lease_no)))
        else:
            permitted = run.lock(conn)
        if permitted:
            if outcome == "done" and run.kind == "generator":
                values["test_id"] = save_test(conn, run, values["test"].encode())
            if outcome == "done" and run.kind == "healer":
                if author_active(conn, run.task_id):
                    values |= save_heal(conn, run, values["test"].encode())
                else:
                    outcome, reason, values = "interrupted", ACCESS_LOST, {"turns": values.get("turns")}
            close(conn, run.id, status, outcome, reason, values)
            event(conn, "agent_changed", run.task_id, run.id, status, f"{run.kind}: {outcome or reason}.")
            if outcome == "provider_error" and run.provider == "anthropic":
                run.fallback = begin_fallback(conn, run)
            elif status == "finished" and run.kind != "healer":
                settle(conn, run, outcome, values.get("test_id"))
            if run.request is not None and run.fallback is None:
                conn.execute("SELECT environments.release_research(%s)", (run.request,))
    return permitted, status, outcome, reason


def execute(conn, run: AgentRun, *, stop: threading.Event | None = None) -> dict:
    stop = stop or sandbox.stop
    environment = sandbox.ENVIRONMENTS[run.target["environment"]]
    output = run.directory / "result.json"
    users: list[dict] = []
    outcome, reason, result, values = None, None, {}, {}

    def tick(*_):
        if stop.is_set():
            raise Finished("interrupted", "запуск агента прерван")
        try:
            return renew(conn, run)
        except psycopg.Error:
            raise Lost from None

    try:
        run.directory.mkdir(mode=0o700, parents=True)
        while not tick():
            stop.wait(STAGE_POLL)
        check_environment(conn, run, tick)
        image = sandbox.find_agent_image(run.test_sha)
        token = secrets.token_urlsafe(32)
        with conn.transaction():
            run.check(conn)
            conn.execute("""
                UPDATE qa.agent_runs SET status = 'running', started_at = clock_timestamp(), token_sha256 = %s
                WHERE id = %s
            """, (hashlib.sha256(token.encode()).hexdigest(), run.id))
            event(conn, "agent_changed", run.task_id, run.id, "running", f"{run.kind}: начата работа.")
        sandbox.start_proxy(run.id, image, environment, sandbox.GATEWAY)
        sandbox.docker(*sandbox.agent_args(run.id, image, environment, run.provider),
                       env={sandbox.MODEL_VARIABLES[run.provider][1]: token})
        users.extend(registry.create_users(conn, run.directory, run.target["environment"], 1, run))
        tick()
        sandbox.run_test(f"qa-{run.id}-test", output, tick, users, limit=TIME_LIMIT,
                         payload=json.dumps(run.input | {"users": users}).encode())
        result = read_result(output, run, users)
        values = describe(run, result)
        outcome = result["outcome"]
        reason = safe(result.get("reason") or "", 300) or None
        if outcome == "provider_error" and not paid(conn):
            outcome, reason = "failed", "платные операции остановлены"
        elif outcome == "provider_error" and bad_request(conn, run):
            outcome = "failed"
        if outcome == "done" and run.kind == "healer" and (rejected := check_heal(run, result["test"], tick)):
            outcome, reason = "rejected", rejected
            if rejected == review.UNSAFE:
                values["diff"] = None
    except Finished as error:
        outcome, reason = error.outcome, error.reason
    except Cancelled as error:
        outcome, reason = "interrupted", str(error)
    except Lost:
        outcome, reason = None, "аренда запуска агента потеряна"
    except sandbox.TimedOut as error:
        outcome, reason = "timeout", str(error)
    except Blocked as error:
        outcome, reason = "interrupted" if stop.is_set() else "failed", str(error)
    except psycopg.Error as error:
        outcome, reason = None, f"ошибка PostgreSQL ({error.sqlstate or 'нет соединения'})"
    except Exception as error:
        outcome, reason = "failed", f"ошибка исполнителя ({type(error).__name__})"
    finally:
        output.unlink(missing_ok=True)
    if sandbox.cleanup(run.id):
        errors = sandbox.cleanup(run.id)
    else:
        errors = []
    errors.extend(registry.revoke_users(conn, run.directory / "users.json"))
    if outcome not in ("done", "rejected"):
        values = values | {"diff": None}
    status, written = "finished", False
    reason = safe(reason, 300) if reason else None
    if errors:
        reason = "ресурсы запуска агента не удалены, требуется восстановление"
    elif outcome is not None:
        try:
            written, status, outcome, reason = finish(conn, run, outcome, reason, values)
        except psycopg.Error:
            written = False
    if written and run.fallback:
        return execute(conn, run.fallback, stop=stop)
    done = written and outcome == "done"
    return {"id": run.id, "status": status if written else "lost", "outcome": outcome if written else None,
            "reason": reason, "written": written, "plan_md": values.get("plan_md") if done else None,
            "test_path": run.input.get("file") if done else None, "test": result.get("test") if done else None,
            "diff": values.get("diff") if done else None, "summary": values.get("summary") if written else None}


EXPIRED = """
    SELECT a.id, a.task_id, a.kind, a.stage_request,
           a.kind <> 'healer' AND EXISTS (SELECT FROM qa.cancellations c WHERE c.task_id = a.task_id)
    FROM qa.agent_runs a
    WHERE a.status IN ('waiting', 'running') AND (a.lease_until IS NULL OR a.lease_until <= clock_timestamp())
"""


def recover(conn) -> list[str]:
    errors = []
    for ident, task_id, kind, *_ in rows(conn, EXPIRED):
        if found := sandbox.cleanup(ident):
            errors.extend(found)
            continue
        with conn.transaction():
            step = one(conn, "SELECT status, step FROM qa.tasks WHERE id = %s FOR UPDATE", (task_id,))
            found = rows(conn, EXPIRED + " AND a.id = %s FOR UPDATE OF a SKIP LOCKED", (ident,))
            if not found:
                continue
            request, cancelled = found[0][3:]
            registry.revoke_pending(conn, ident)
            if request is not None:
                conn.execute("SELECT environments.release_research(%s)", (request,))
            close(conn, ident, "cancelled" if cancelled else "finished", None if cancelled else "interrupted",
                  "задача отменена" if cancelled else "запуск агента прерван", {})
            event(conn, "agent_changed", task_id, ident, "cancelled" if cancelled else "finished",
                  f"{kind}: {'задача отменена' if cancelled else 'interrupted'}.")
            if not cancelled and (step["status"], step["step"]) == ("generating", STEPS.get(kind)):
                fail_task(conn, task_id, FAILURES["interrupted"])
        (AGENTS / ident / "result.json").unlink(missing_ok=True)
    for path in AGENTS.glob("*/users.json"):
        errors.extend(registry.update_copy(conn, path))
    return errors
