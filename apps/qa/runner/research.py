import contextlib
import json
import queue
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
from psycopg.rows import dict_row, tuple_row
from psycopg.types.json import Jsonb

from . import attempt, files, protocol, registry, sandbox, verdict
from .catalog import RESEARCH_FILES
from .checks import Blocked, DATA, clean, make_opener, now, read_version, wake

RESEARCHES = DATA / "researches"
CLARIFICATIONS = 2
OPERATIONS = protocol.LIMITS["operations"]
TIME_LIMIT = protocol.LIMITS["timeMs"] / 1000
READY_LIMIT = 60
GRACE = 10
POLL = 0.5
STAGE_POLL = 1
OUTCOMES = ("done", "failed", "blocked", "replan", "interrupted")


class Finished(Exception):
    def __init__(self, outcome, reason):
        super().__init__(reason)
        self.outcome = outcome
        self.reason = reason


class Cancelled(Exception):
    pass


class Lost(Exception):
    pass


@dataclass
class Research:
    id: str
    task_id: str
    plan_version: int
    lease_no: int
    environment: str
    target: dict
    test_sha: str
    request: int | None
    author_name: str
    data: frozenset
    criteria: frozenset
    directory: Path = field(init=False)
    held: bool = False

    def __post_init__(self):
        self.directory = RESEARCHES / self.id

    def lock(self, conn) -> bool:
        return conn.execute("""
            SELECT 1 FROM qa.researches r JOIN qa.tasks t ON t.id = r.task_id
            WHERE r.id = %s AND r.lease_no = %s AND r.status IN ('waiting', 'running')
              AND r.lease_until > clock_timestamp() AND t.status = 'generating' AND t.step = 'research'
              AND t.plan_version = r.plan_version
            FOR UPDATE OF r
        """, (self.id, self.lease_no)).fetchone() is not None

    def check(self, conn) -> None:
        if not self.lock(conn):
            raise Blocked("аренда исследования отозвана или истекла")


def one(conn, query, params=()):
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(query, params).fetchone()


def rows(conn, query, params=()):
    with conn.cursor(row_factory=tuple_row) as cursor:
        return cursor.execute(query, params).fetchall()


def scalar(conn, query, params=()):
    return rows(conn, query, params)[0][0]


def cancellation(conn, task_id: str) -> str | None:
    row = one(conn, """
        SELECT c.reason, s.state, s.suspension_seq, s.is_test, t.suspension_seq AS expected, t.status
        FROM qa.tasks t JOIN qa.profiles p ON p.id = t.author_id
        LEFT JOIN LATERAL access.account_status(p.account_id) s ON true
        LEFT JOIN qa.cancellations c ON c.task_id = t.id WHERE t.id = %s
        FOR UPDATE OF t
    """, (task_id,))
    if row["reason"]:
        return row["reason"]
    if row["state"] == "active" and not row["is_test"] and row["suspension_seq"] == row["expected"]:
        return None
    reason = "access_suspended" if row["state"] in ("active", "suspended") else "access_revoked"
    inserted = rows(conn, """
        INSERT INTO qa.cancellations (task_id, reason) VALUES (%s, %s) ON CONFLICT (task_id) DO NOTHING RETURNING reason
    """, (task_id, reason))
    if not inserted:
        return scalar(conn, "SELECT reason FROM qa.cancellations WHERE task_id = %s", (task_id,))
    conn.execute("UPDATE qa.tasks SET version = version + 1, updated_at = statement_timestamp() WHERE id = %s",
                 (task_id,))
    conn.execute("SELECT qa.append_event(%s, 'cancel_requested', %s, %s, NULL, %s)",
                 (task_id, task_id, row["status"], reason))
    return reason


def begin(conn, task_id: str, proposal_id: int | None = None) -> Research:
    if not isinstance(task_id, str) or not task_id.startswith("tsk_") or len(task_id) > 68:
        raise Blocked("неверный идентификатор задачи")
    registry.check_role(conn)
    query = "SELECT id, author_name, kind, status, step, plan_version FROM qa.tasks WHERE id = %s"
    with conn.transaction():
        task = one(conn, query + " FOR UPDATE", (task_id,))
        if task is None or (task["kind"], task["status"], task["step"]) != ("text", "generating", "research"):
            raise Blocked("задача не ожидает исследования")
        cancelled = cancellation(conn, task_id)
    if cancelled:
        raise Blocked("задача отменена")
    with conn.transaction():
        if one(conn, query + " FOR UPDATE", (task_id,)) != task:
            raise Blocked("задача изменилась во время проверки")
        plan = one(conn, """
            SELECT status, target, test_sha, criteria, data FROM qa.plans WHERE task_id = %s AND version = %s
        """, (task_id, task["plan_version"]))
        if plan is None or plan["status"] != "approved":
            raise Blocked("план задачи не подтверждён")
        target = plan["target"]
        attempt.validate(target, "smoke", 0, plan["test_sha"])
        data = plan["data"]
        if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
            raise Blocked("неверные данные плана")
        criteria = frozenset(c.get("id") for c in plan["criteria"] if isinstance(c, dict) and isinstance(c.get("id"), str))
        if proposal_id is not None and not one(conn, """
            SELECT 1 FROM qa.proposals WHERE id = %s AND task_id = %s AND plan_version = %s
        """, (proposal_id, task_id, task["plan_version"])):
            raise Blocked("предложение операций не относится к текущему плану")
        research_id = "rsh_" + secrets.token_hex(12)
        try:
            with conn.transaction():
                lease_no = one(conn, """
                    INSERT INTO qa.researches (id, task_id, plan_version, environment, target, proposal_id)
                    VALUES (%s, %s, %s, %s, %s, %s) RETURNING lease_no
                """, (research_id, task_id, task["plan_version"], target["environment"], Jsonb(target),
                      proposal_id))["lease_no"]
        except psycopg.errors.UniqueViolation:
            raise Blocked("у задачи уже есть незавершённое исследование") from None
        request = None
        if target["environment"] == "stage":
            request = scalar(conn, "SELECT environments.request_research(%s, %s)", (task_id, task["author_name"]))
            conn.execute("UPDATE qa.researches SET stage_request = %s WHERE id = %s", (request, research_id))
    return Research(research_id, task_id, task["plan_version"], lease_no, target["environment"], target,
                    plan["test_sha"], request, task["author_name"], frozenset(data.values()), criteria)


def allowed(conn, research: Research) -> bool:
    return research.lock(conn) and (
        not research.held or scalar(conn, "SELECT environments.renew_research(%s)", (research.request,))
    )


def renew(conn, research: Research) -> None:
    with conn.transaction():
        reason = cancellation(conn, research.task_id)
        if reason is None:
            if not allowed(conn, research):
                raise Lost
            conn.execute("UPDATE qa.researches SET lease_until = clock_timestamp() + interval '15 seconds' "
                         "WHERE id = %s", (research.id,))
    if reason:
        raise Cancelled(reason)


def poll_stage(conn, research: Research, take: bool = True) -> bool:
    with conn.transaction():
        reason = cancellation(conn, research.task_id)
        if reason is None:
            if not research.lock(conn):
                raise Lost
            conn.execute("UPDATE qa.researches SET lease_until = clock_timestamp() + interval '15 seconds' "
                         "WHERE id = %s", (research.id,))
            if take and research.request is not None and not research.held:
                research.held = scalar(conn, "SELECT environments.take_research(%s)", (research.request,))
    if reason:
        raise Cancelled(reason)
    return research.request is None or research.held


def wait_stage(conn, research: Research, stop: threading.Event) -> None:
    while True:
        if stop.is_set():
            raise Finished("interrupted", "исследование прервано до получения stage")
        if poll_stage(conn, research):
            return
        stop.wait(STAGE_POLL)


def plan_error(op, research: Research) -> str | None:
    reason = protocol.validate_message({"type": "operation", "id": 1, "op": op})
    if reason:
        return reason
    if op["action"] in protocol.ASSERTIONS and op["criterion"] not in research.criteria:
        return "unknown_criterion"
    for key in ("value", "option"):
        if key in op and op[key] not in research.data:
            return "not_in_plan"
    if op["action"] in ("text", "value") and op["expected"] not in research.data:
        return "not_in_plan"
    return None


def check_operations(operations, research: Research) -> None:
    if not isinstance(operations, list) or not 1 <= len(operations) <= OPERATIONS:
        raise Finished("failed", "последовательность операций пуста или длиннее предела")
    for index, op in enumerate(operations, 1):
        if reason := plan_error(op, research):
            raise Finished("failed", f"операция {index} отклонена: {reason}")


class Channel:
    def __init__(self, name: str):
        self.name = name
        self.process = subprocess.Popen(
            ["docker", "start", "-ai", name], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
        self.lines = queue.Queue()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        total, buffer = 0, b""
        try:
            while chunk := self.process.stdout.read1(65536):
                total += len(chunk)
                if total > protocol.LIMITS["output"]:
                    self.lines.put(("error", "превышен предел вывода программы"))
                    return
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    self.lines.put(("line", line))
                if len(buffer) > protocol.LIMITS["outputLine"]:
                    self.lines.put(("error", "строка вывода программы длиннее предела"))
                    return
        except (OSError, ValueError):
            pass
        finally:
            self.lines.put(("eof", None))

    def send(self, message: dict) -> None:
        data = protocol.encode(message)
        if len(data) > protocol.LIMITS["inputLine"]:
            raise Finished("failed", "сообщение программе длиннее предела")
        try:
            self.process.stdin.write(data + b"\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            raise Finished("blocked", "программа исследования закрыла канал") from None

    def receive(self, deadline: float, tick) -> bytes:
        tick()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise Finished("failed", "превышен предел времени исследования")
            try:
                kind, value = self.lines.get(timeout=min(POLL, left))
            except queue.Empty:
                tick()
                continue
            if kind == "line":
                return value
            if kind == "eof":
                raise Finished("blocked", "программа исследования завершилась без ответа")
            raise Finished("blocked", value)

    def close(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            self.process.stdin.close()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(Blocked):
                sandbox.docker("kill", self.name, timeout=10)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.process.wait(10)
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait()
        self.reader.join(10)
        with contextlib.suppress(OSError, ValueError):
            self.process.stdout.close()


def answer(channel: Channel, deadline: float, tick, users: list[dict]) -> dict:
    raw = channel.receive(deadline, tick)
    if users and files.contains_credentials(files.unescape(raw), users):
        raise Finished("blocked", "в выводе программы найдены данные входа")
    message, error = protocol.parse_line(raw, protocol.LIMITS["outputLine"])
    if error or protocol.validate_result(message):
        raise Finished("blocked", "программа исследования нарушила протокол")
    if message["type"] == "error":
        raise Finished("blocked", f"программа исследования остановилась: {message['reason']}")
    return message


def source_of(op: dict) -> str | None:
    if op["action"] in ("optionsEqualCatalog", "replyReceived"):
        return "api"
    if op["action"] in ("text", "value"):
        return "plan"
    if op["action"] in ("visible", "hidden", "checked"):
        return "criterion"
    return None


def explore(channel, research, operations, clarify, tick, users, record, watch):
    deadline = time.monotonic() + TIME_LIMIT
    channel.send({"type": "start", "users": users})
    ready = answer(channel, time.monotonic() + READY_LIMIT, tick, users)
    if ready["type"] != "ready":
        raise Finished("blocked", "программа исследования не подтвердила готовность")
    record["chromium"] = ready["chromium"]
    pending, position, sent = list(operations), 0, 0
    while position < len(pending):
        op = pending[position]
        if sent >= OPERATIONS:
            raise Finished("failed", f"превышен предел операций исследования: {OPERATIONS}")
        if time.monotonic() >= deadline:
            raise Finished("failed", "превышен предел времени исследования")
        sent += 1
        channel.send({"type": "operation", "id": sent, "op": op})
        result = answer(channel, deadline + GRACE, tick, users)
        if result["type"] != "result" or result["id"] != sent:
            raise Finished("blocked", "программа исследования нарушила протокол")
        record["denied_requests"] = result["denied"]
        record["elements"] = result["elements"]
        entry = {
            "index": sent, "op": op, "criterion": op.get("criterion"), "expected_source": source_of(op),
            "status": result["status"], "reason": result["reason"], "expected": result["expected"],
            "observed": result["observed"], "truncated": result["truncated"], "enabled": result["enabled"],
            "page": result["page"],
            "clarification": len(record["clarifications"]),
        }
        record["operations"].append(entry)
        if result["status"] in ("ok", "mismatch"):
            watch("during")
            if result["status"] == "mismatch":
                record["discrepancies"].append({key: entry[key] for key in (
                    "index", "criterion", "expected_source", "expected", "observed", "truncated")} | {"op": op})
            position += 1
            continue
        if result["status"] == "unresolved":
            info = {"index": sent, "operation": op, "reason": result["reason"], "candidates": result["candidates"],
                    "elements": result["elements"], "number": len(record["clarifications"]) + 1}
            record["clarifications"].append({key: info[key] for key in ("index", "reason", "candidates", "number")})
            if len(record["clarifications"]) > CLARIFICATIONS:
                raise Finished("failed", f"элемент не определён после {CLARIFICATIONS} уточнений: {result['reason']}")
            replacement = clarify(info)
            if not isinstance(replacement, list) or not replacement:
                raise Finished("failed", f"уточнение не получено: {result['reason']}")
            check_operations(replacement, research)
            pending = pending[:position] + replacement
            continue
        if result["status"] == "rejected":
            raise Finished("blocked", f"программа отклонила проверенную операцию: {result['reason']}")
        raise Finished("blocked", f"страница не готова: {result['reason']}")
    channel.send({"type": "close"})


def finish(conn, research: Research, status: str, outcome: str | None, reasons: list[str], result: dict | None,
           cancelled: bool = False) -> tuple[bool, str, str | None, list[str]]:
    with conn.transaction():
        if reason := cancellation(conn, research.task_id):
            status, outcome, cancelled = "cancelled", None, True
            reasons = reasons if reasons == [reason] else [reason]
        if cancelled:
            permitted = conn.execute("""
                SELECT 1 FROM qa.researches r WHERE id = %s AND lease_no = %s AND status IN ('waiting', 'running')
                  AND EXISTS (SELECT FROM qa.cancellations c WHERE c.task_id = r.task_id)
                FOR UPDATE
            """, (research.id, research.lease_no)).fetchone() is not None
        else:
            permitted = allowed(conn, research)
        if research.request is not None:
            conn.execute("SELECT environments.release_research(%s)", (research.request,))
        if permitted:
            conn.execute("""
                UPDATE qa.researches SET status = %s, outcome = %s, reasons = %s, result = %s,
                       finished_at = clock_timestamp(), lease_until = NULL WHERE id = %s
            """, (status, outcome, reasons, Jsonb(result) if result is not None else None, research.id))
    return permitted, status, outcome, reasons


def run(conn, task_id: str, operations: list, clarify, *, lock=contextlib.nullcontext,
        stop: threading.Event | None = None) -> dict:
    return execute(conn, begin(conn, task_id), operations, clarify, lock=lock, stop=stop)


def execute(conn, research: Research, operations: list, clarify, *, lock=contextlib.nullcontext,
            stop: threading.Event | None = None) -> dict:
    stop = stop or sandbox.stop
    task_id = research.task_id
    environment = sandbox.ENVIRONMENTS[research.environment]
    record = {
        "research_id": research.id, "task_id": task_id, "plan_version": research.plan_version,
        "environment": research.environment, "target": research.target, "test_sha": research.test_sha,
        "image": None, "chromium": None, "started_at": now(), "finished_at": None,
        "limits": {"operations": OPERATIONS, "seconds": int(TIME_LIMIT), "clarifications": CLARIFICATIONS},
        "operations": [], "discrepancies": [], "clarifications": [], "versions": [], "elements": [],
        "denied_requests": 0, "browser_started": False,
    }
    users: list[dict] = []
    opener = None
    outcome, status, reasons, cancelled = "done", "finished", [], False
    channel = None

    def tick():
        if stop.is_set():
            raise Finished("interrupted", "исследование прервано")
        try:
            renew(conn, research)
        except psycopg.Error:
            raise Lost from None

    def watch(phase):
        current, url = registry.current(conn, research.environment)
        if current != research.target:
            raise Finished("replan", "запись среды в реестре изменилась после подтверждения плана")
        if url != f"https://{environment.host}":
            raise Finished("blocked", "адрес реестра не соответствует настроенной среде")
        awake = phase != "before" or wake(opener, url, tick)
        version = read_version(opener, f"{url}/api/version", phase)
        record["versions"].append(version)
        if phase != "during":
            with conn.transaction():
                research.check(conn)
                registry.measure(conn, research.target, version)
        if not awake:
            raise Finished("blocked", verdict.UNAVAILABLE)
        if "error" in version:
            raise Finished("blocked", "версию среды не удалось прочитать")
        if version["commit"] is None:
            raise Finished("blocked", "commit среды равен null, сборка не подтверждена")
        if version["commit"] != research.target["commit_sha"]:
            raise Finished("replan", "commit среды не равен SHA подтверждённого плана")
        if len({v["instance"] for v in record["versions"] if "instance" in v}) > 1:
            raise Finished("replan", "instance среды изменился: процесс чата перезапускался")

    try:
        research.directory.mkdir(mode=0o700, parents=True)
        opener = make_opener(sandbox.ROOT_CA)
        check_operations(operations, research)
        if research.request is not None:
            wait_stage(conn, research, stop)
        try:
            browser = lock()
            browser.__enter__()
        except Blocked:
            raise Finished("blocked", "браузер занят действующим исполнителем") from None
        try:
            with conn.transaction():
                research.check(conn)
                conn.execute("UPDATE qa.researches SET status = 'running' WHERE id = %s", (research.id,))
            watch("before")
            image, hashes = sandbox.find_image(research.test_sha)
            if not RESEARCH_FILES <= set(hashes):
                raise Finished("blocked", "в образе тестов нет программы исследования")
            record["image"] = image["id"]
            tick()
            sandbox.check_stop()
            sandbox.start_proxy(research.id, image["id"], environment)
            sandbox.docker(*sandbox.research_args(research.id, image["id"], environment))
            users.extend(registry.create_users(conn, research.directory, research.environment, 1, research))
            tick()
            record["browser_started"] = True
            channel = Channel(f"qa-{research.id}-test")
            explore(channel, research, operations, clarify, tick, users, record, watch)
            channel.close()
            channel = None
            watch("after")
        finally:
            if channel:
                with contextlib.suppress(Exception):
                    sandbox.docker("kill", channel.name, timeout=10)
                channel.close()
            browser.__exit__(None, None, None)
    except Finished as error:
        outcome, reasons = error.outcome, [error.reason]
    except Cancelled as error:
        outcome, status, cancelled, reasons = None, "cancelled", True, [str(error)]
    except Lost:
        outcome, reasons = None, ["аренда исследования потеряна"]
    except Blocked as error:
        outcome, reasons = "blocked", [str(error)]
    except psycopg.Error as error:
        outcome, reasons = None, [f"ошибка PostgreSQL ({error.sqlstate or 'нет соединения'})"]
    except Exception as error:
        outcome, reasons = "blocked", [f"ошибка исполнителя ({type(error).__name__})"]
    errors = sandbox.cleanup(research.id)
    if errors:
        errors = sandbox.cleanup(research.id)
    with contextlib.suppress(psycopg.Error):
        errors.extend(registry.revoke_users(conn, research.directory / "users.json"))
    record["finished_at"] = now()
    record["cleanup_errors"] = errors
    if users and files.contains_credentials(json.dumps(record, ensure_ascii=False).encode(), users):
        record = {key: record[key] for key in ("research_id", "task_id", "plan_version", "started_at", "finished_at")}
        outcome, reasons = ("blocked" if outcome else outcome), reasons + ["в результате найдены данные входа"]
    written = False
    if errors:
        reasons = reasons + ["ресурсы исследования не удалены, требуется восстановление"]
    else:
        if outcome is not None or cancelled:
            try:
                written, status, outcome, reasons = finish(conn, research, status, outcome, reasons, record, cancelled)
            except Exception:
                written = False
        if not written and research.request is not None:
            with contextlib.suppress(psycopg.Error):
                conn.execute("SELECT environments.release_research(%s)", (research.request,))
    return {"id": research.id, "status": status if written else "lost", "outcome": outcome if written else None,
            "reasons": [clean(reason) for reason in reasons], "result": record, "written": written}


EXPIRED = """
    SELECT r.id, r.stage_request, EXISTS (SELECT FROM qa.cancellations c WHERE c.task_id = r.task_id)
    FROM qa.researches r
    WHERE r.status IN ('waiting', 'running') AND (r.lease_until IS NULL OR r.lease_until <= clock_timestamp())
"""


def recover(conn) -> list[str]:
    errors = []
    for research_id, _, _ in rows(conn, EXPIRED):
        if found := sandbox.cleanup(research_id):
            errors.extend(found)
            continue
        with conn.transaction():
            found = rows(conn, EXPIRED + " AND r.id = %s FOR UPDATE OF r SKIP LOCKED", (research_id,))
            if not found:
                continue
            _, request, cancelled = found[0]
            registry.revoke_pending(conn, research_id)
            if request is not None:
                conn.execute("SELECT environments.release_research(%s)", (request,))
            conn.execute("""
                UPDATE qa.researches SET status = %s, outcome = %s, reasons = reasons || %s::text[],
                       finished_at = clock_timestamp(), lease_until = NULL WHERE id = %s
            """, ("cancelled" if cancelled else "finished", None if cancelled else "interrupted",
                  ["cancelled" if cancelled else "interrupted"], research_id))
    for path in RESEARCHES.glob("*/users.json"):
        errors.extend(registry.update_copy(conn, path))
    return errors
