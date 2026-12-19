import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
from psycopg.types.json import Jsonb

from apps.qa.changes import reader
from apps.qa.changes.reader import ChangesError
from apps.qa.runner import files as safety
from apps.qa.runner import generate as files
from app import actions, model_calls, planner, queries
from app.db import one
from app.errors import Error

LEASE = "15 seconds"
TICK = 0.5
MAX_TOKENS = 1500
REASON_LIMIT = 2000
STEPS = ("research", "generate", "verify")
UNSAFE = ("Файл, утверждения или подтверждённый критерий содержат данные, похожие на ключ, учётные данные или путь "
          "на машине. Сверка моделью не выполнялась.")
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["accepted", "reason", "criteria"],
    "properties": {
        "accepted": {"type": "boolean"},
        "reason": {"type": "string"},
        "criteria": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["id", "checked", "reason"],
            "properties": {"id": {"type": "string"}, "checked": {"type": "boolean"}, "reason": {"type": "string"}},
        }},
    },
}
PROMPT = """Ты независимо сверяешь файл теста Playwright для чата vibe-chat с подтверждёнными критериями QA Studio.
Данные содержат только file с текстом теста и criteria с подтверждёнными критериями. Других сведений нет.
Методы объекта chat задаёт доверенная фикстура: open открывает чат и ждёт сеанс и каталог моделей, reload обновляет
вкладку и ждёт то же, click, fill, press и select выполняют действие над единственным элементом с указанной ролью и
точным именем, expectVisible, expectHidden, expectText, expectValue, expectChecked и expectOptionsEqualCatalog проверяют
элемент. Первый аргумент утверждения равен номеру шага, второй равен id критерия. expectOptionsEqualCatalog сравнивает
группу «Текстовые модели» с ответом GET /api/models той же загрузки страницы.
Для каждого критерия из criteria верни id, checked и короткое reason. checked = true, только если тест выполняет
ключевое действие критерия и после него проверяет ожидаемый результат именно того элемента и значения, которые указаны
в критерии. Ожидание должно следовать из критерия, а не из наблюдения. Для сохранения состояния значение должно
отличаться от исходного, проверяться до и после обновления вкладки и не устанавливаться заново после обновления.
accepted = true только при checked = true для всех критериев. reason объясняет решение по-русски."""


class Context:
    def __init__(self, dsn, repositories, transport):
        self.dsn = dsn
        self.repositories = repositories
        self.transport = transport
        self.mode = "mock" if isinstance(transport, httpx.MockTransport) else "live"


async def claim(conn, task_id):
    row = await one(conn, f"""
        UPDATE qa.tasks t SET lease_no = nextval('qa.task_leases'), lease_until = clock_timestamp() + interval '{LEASE}'
        WHERE id = %s AND kind = 'text' AND status = 'generating' AND step = ANY(%s)
          AND (lease_until IS NULL OR lease_until < clock_timestamp())
          AND NOT EXISTS (SELECT FROM qa.cancellations c WHERE c.task_id = t.id)
          AND NOT EXISTS (SELECT FROM qa.researches r WHERE r.task_id = t.id AND r.status IN ('waiting', 'running'))
        RETURNING lease_no
    """, (task_id, list(STEPS)))
    return row and row["lease_no"]


async def renew(dsn, task_id, lease_no, stop):
    async with await planner.connect(dsn) as conn:
        while not stop.is_set():
            await conn.execute(f"""
                UPDATE qa.tasks SET lease_until = clock_timestamp() + interval '{LEASE}'
                WHERE id = %s AND lease_no = %s AND lease_until > clock_timestamp() AND status = 'generating'
            """, (task_id, lease_no))
            try:
                await asyncio.wait_for(stop.wait(), TICK)
            except TimeoutError:
                pass


async def owned(conn, task_id, lease_no, step):
    row = await one(conn, """
        SELECT lease_no = %s AND lease_until > clock_timestamp() AS live FROM qa.tasks WHERE id = %s FOR UPDATE
    """, (lease_no, task_id))
    if not row or not row["live"]:
        return None
    task = await queries.task(conn, task_id)
    if task.status != "generating" or task.step != step or task.cancel:
        return None
    return task


def guard(context, lease_no, test_id):
    baseline = {}

    async def check(conn, task):
        row = await one(conn, """
            SELECT lease_no = %s AND lease_until > clock_timestamp() AS live FROM qa.tasks WHERE id = %s
        """, (lease_no, task.id))
        if "id" not in baseline:
            baseline["id"] = (await one(conn, "SELECT coalesce(max(id), 0) AS id FROM qa.model_calls WHERE task_id = %s",
                                        (task.id,)))["id"]
        return bool(row and row["live"]) and task.mode == context.mode and not task.cancel \
            and (task.status, task.step, task.test_id) == ("generating", "verify", test_id) \
            and not await answered(conn, task, baseline["id"])
    return check


async def answered(conn, task, before=None):
    return bool(await one(conn, """
        SELECT 1 FROM qa.model_calls
        WHERE task_id = %s AND task_version = %s AND purpose = 'verify' AND state = 'ok'
          AND (%s::bigint IS NULL OR id <= %s)
    """, (task.id, task.version, before, before)))


async def lost_result(conn, task_id, lease_no, version):
    async with conn.transaction():
        task = await owned(conn, task_id, lease_no, "verify")
        if task and task.version == version and await answered(conn, task) and not await one(conn, """
            SELECT 1 FROM qa.verifications v JOIN qa.tests t ON t.file_sha256 = v.file_sha256
            WHERE t.id = %s AND v.task_id = %s AND v.plan_version = %s
        """, (task.test_id, task.id, task.plan_version)) and await model_calls.check_access(conn, task):
            await model_calls.fail(conn, task, "result_not_saved")


async def fail(conn, task_id, lease_no, step, reason, version=None):
    async with conn.transaction():
        task = await owned(conn, task_id, lease_no, step)
        if task and (version is None or task.version == version) and await model_calls.check_access(conn, task):
            await model_calls.fail(conn, task, reason)


async def approved_plan(conn, task):
    plan = await one(conn, "SELECT * FROM qa.plans WHERE task_id = %s AND version = %s", (task.id, task.plan_version))
    return plan if plan and plan["status"] == "approved" else None


async def finished_research(conn, task):
    latest = await one(conn, """
        SELECT r.id, r.outcome, r.result FROM qa.researches r
        WHERE r.task_id = %s AND r.plan_version = %s AND r.status = 'finished'
        ORDER BY r.finished_at DESC, r.id DESC LIMIT 1
    """, (task.id, task.plan_version))
    if latest and await one(conn, "SELECT 1 FROM qa.tests WHERE research_id = %s", (latest["id"],)):
        return None
    return latest


def unsafe(*values):
    try:
        safety.scan(json.dumps(values, ensure_ascii=False, default=str).encode())
    except safety.Refused:
        return True
    return False


async def step_changed(conn, task, step, detail):
    await conn.execute("""
        UPDATE qa.tasks SET step = %s, version = version + 1, updated_at = clock_timestamp() WHERE id = %s
    """, (step, task.id))
    await actions.event(conn, None, task.id, "task_changed", task.id, "generating", detail)


async def advance(conn, task_id, lease_no):
    async with conn.transaction():
        task = await owned(conn, task_id, lease_no, "research")
        if not task or not await model_calls.check_access(conn, task):
            return False
        research = await finished_research(conn, task)
        if not research or research["outcome"] != "done" or not await approved_plan(conn, task):
            return False
        await step_changed(conn, task, "generate", "Исследование завершено, создаётся файл теста.")
        return True


async def generate(conn, task_id, lease_no):
    async with conn.transaction():
        task = await owned(conn, task_id, lease_no, "generate")
        if not task or not await model_calls.check_access(conn, task):
            return False
        plan = await approved_plan(conn, task)
        research = await finished_research(conn, task)
        if not plan:
            await model_calls.fail(conn, task, "plan_not_approved")
            return False
        if not research or research["outcome"] != "done":
            await model_calls.fail(conn, task, "research_missing")
            return False
        try:
            built = files.build(research["result"], plan, task.id)
        except files.Rejected:
            await model_calls.fail(conn, task, "generation_failed")
            return False
        if unsafe(built["data"].decode(), built["assertions"], built["observations"]):
            await model_calls.fail(conn, task, "unsafe_content")
            return False
        test_id = "tst_" + uuid4().hex
        await conn.execute("""
            INSERT INTO qa.tests (id, task_id, plan_version, scenario_id, status, path, file_sha256, assertions,
                                  content, research_id, observations)
            VALUES (%s, %s, %s, %s, 'generated', %s, %s, %s, %s, %s, %s)
        """, (test_id, task.id, task.plan_version, built["scenario_id"], built["path"], built["file_sha256"],
              Jsonb(built["assertions"]), built["data"], research["id"], Jsonb(built["observations"])))
        await actions.event(conn, None, task.id, "test_changed", test_id, "generated", "Файл создан.")
        await conn.execute("UPDATE qa.tasks SET test_id = %s WHERE id = %s", (test_id, task.id))
        await step_changed(conn, task, "verify", "Файл теста создан, начата сверка.")
        return True


async def decide(conn, task, test_id, decision, detail):
    accepted = decision["structure_ok"] and decision["review_ok"]
    status = "verified" if accepted else "rejected"
    await conn.execute("""
        UPDATE qa.tests SET status = %s, structure_ok = %s, review_ok = %s, review_reason = %s, checked_at = %s
        WHERE id = %s AND status = 'generated'
    """, (status, decision["structure_ok"], decision["review_ok"], decision["reason"], decision["checked_at"], test_id))
    await actions.event(conn, None, task.id, "test_changed", test_id, status, detail)
    if accepted:
        await step_changed(conn, task, "start", "Тест прошёл сверку.")
        return
    await conn.execute("""
        UPDATE qa.tasks SET status = 'failed', reason = 'test_rejected', version = version + 1,
               updated_at = clock_timestamp() WHERE id = %s
    """, (task.id,))
    await actions.event(conn, None, task.id, "task_changed", task.id, "failed", "test_rejected")


async def record(conn, task, test, structure_ok, review_ok, reason, call_id):
    return await one(conn, """
        INSERT INTO qa.verifications (task_id, plan_version, file_sha256, structure_ok, review_ok, reason, call_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *
    """, (task.id, task.plan_version, test["file_sha256"], structure_ok, review_ok, reason[:REASON_LIMIT], call_id))


def answer_check(plan):
    ids = [item["id"] for item in plan["criteria"]]

    def check(answer):
        listed = [item["id"] for item in answer["criteria"]]
        if sorted(listed) != sorted(ids):
            raise ChangesError("invalid_response", "ответ не перечисляет каждый критерий ровно один раз")
        for text in [answer["reason"], *(item["reason"] for item in answer["criteria"])]:
            planner.plain(text)
        if answer["accepted"] != all(item["checked"] for item in answer["criteria"]):
            raise ChangesError("invalid_response", "решение не согласовано с проверкой критериев")
    return check


def explanation(answer):
    lines = [answer["reason"].strip()]
    for item in answer["criteria"]:
        state = "проверен" if item["checked"] else "не проверен"
        lines.append(f"{item['id']}: {state}. {item['reason'].strip()}")
    return "\n".join(lines)


def structure_reason(result, test, plan):
    if not result["ok"]:
        line = f", строка {result['line']}" if isinstance(result.get("line"), int) else ""
        return f"Скрипт проверки отклонил файл: {result['reason']}{line}."
    try:
        files.structure(files.parsed_steps(result), plan, test["assertions"], test["scenario_id"], test["observations"])
    except files.Rejected as error:
        return f"Структура теста отклонена ({error.code}): {error}."
    return None


async def verify(conn, context, task_id, lease_no):
    async with conn.transaction():
        task = await owned(conn, task_id, lease_no, "verify")
        if not task or not await model_calls.check_access(conn, task):
            return False
        if task.mode != context.mode:
            await model_calls.fail(conn, task, "model_configuration")
            return False
        plan = await approved_plan(conn, task)
        test = await one(conn, """
            SELECT id, plan_version, status, file_sha256, content, assertions, observations, scenario_id
            FROM qa.tests WHERE id = %s
        """, (task.test_id,))
        content = test and test["content"]
        if not plan or not content or test["status"] != "generated" or test["plan_version"] != task.plan_version \
                or files.digest(content) != test["file_sha256"]:
            await model_calls.fail(conn, task, "test_invalid")
            return False
        prior = await one(conn, """
            SELECT * FROM qa.verifications WHERE task_id = %s AND plan_version = %s AND file_sha256 = %s
        """, (task.id, task.plan_version, test["file_sha256"]))
        if prior:
            await decide(conn, task, test["id"], prior, "Решение сверки взято для того же файла и версии критерия.")
            return True
        if await one(conn, """
            SELECT 1 FROM qa.model_calls WHERE task_id = %s AND task_version = %s AND purpose = 'verify' AND state = 'ok'
        """, (task.id, task.version)):
            await model_calls.fail(conn, task, "result_not_saved")
            return False
        if unsafe(content.decode(errors="replace"), plan["criteria"], test["assertions"], test["observations"]):
            decision = await record(conn, task, test, False, None, UNSAFE, None)
            await decide(conn, task, test["id"], decision, "Файл или критерий не прошли проверку безопасности.")
            return True
    try:
        result = await asyncio.to_thread(files.check_file, content, plan["test_sha"], context.repositories)
        reason = structure_reason(result, test, plan)
    except files.CheckerFailed:
        await fail(conn, task_id, lease_no, "verify", "check_unavailable", task.version)
        return False
    if reason:
        async with conn.transaction():
            current = await owned(conn, task_id, lease_no, "verify")
            if not current or current.version != task.version or current.test_id != test["id"] \
                    or not await model_calls.check_access(conn, current):
                return False
            decision = await record(conn, current, test, False, None, reason, None)
            await decide(conn, current, test["id"], decision, "Структура теста отклонена до сверки моделью.")
        return True

    async def apply(conn, current, answer, call):
        decision = await record(conn, current, test, True, answer["accepted"], explanation(answer), call["id"])
        await decide(conn, current, test["id"], decision, "Сверка с критерием завершена.")

    try:
        await model_calls.call_model(
            conn, "verify", task_id, task.author.id, PROMPT, SCHEMA, MAX_TOKENS,
            data={"file": content.decode(), "criteria": plan["criteria"]}, validate=answer_check(plan),
            transport=context.transport, version=task.version, guard=guard(context, lease_no, test["id"]), apply=apply,
        )
    except Error as exc:
        if exc.code == "access_unavailable":
            raise
        if exc.code not in ("decision_not_allowed", "result_not_saved"):
            await fail(conn, task_id, lease_no, "verify", exc.code, task.version)
        else:
            await lost_result(conn, task_id, lease_no, task.version)
        return False
    return True


async def process(context, task_id):
    async with await planner.connect(context.dsn) as conn:
        await model_calls.recover_calls(conn, task_id)
        lease_no = await claim(conn, task_id)
        if not lease_no:
            return None
        stop = asyncio.Event()
        renewal = asyncio.create_task(renew(context.dsn, task_id, lease_no, stop))
        try:
            for _ in STEPS:
                task = await queries.task(conn, task_id)
                if task.status != "generating" or task.step not in STEPS:
                    break
                step = {"research": lambda: advance(conn, task_id, lease_no),
                        "generate": lambda: generate(conn, task_id, lease_no),
                        "verify": lambda: verify(conn, context, task_id, lease_no)}[task.step]
                if not await step():
                    break
        finally:
            stop.set()
            await asyncio.gather(renewal, return_exceptions=True)
            if not conn.closed:
                await conn.execute("UPDATE qa.tasks SET lease_until = NULL WHERE id = %s AND lease_no = %s",
                                   (task_id, lease_no))
        return await queries.task(conn, task_id)


def load_mock(path: Path):
    try:
        if path.stat().st_size > 1048576:
            raise ValueError
        answers = json.loads(path.read_bytes())["answers"]
        if not isinstance(answers, list) or not answers:
            raise ValueError
        for entry in answers:
            if not isinstance(entry, dict) or set(entry) not in ({"answer"}, {"status", "body"}):
                raise ValueError
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise SystemExit("Файл подменённых ответов не найден или не соответствует формату.") from None
    return answers


def mock_transport(answers):
    used = [0]

    async def handle(request):
        entry = answers[min(used[0], len(answers) - 1)]
        used[0] += 1
        if "answer" not in entry:
            return httpx.Response(entry["status"], json=entry["body"])
        text = json.dumps(entry["answer"], ensure_ascii=False)
        tokens = len(request.content) // 4, len(text) // 4
        if "messages" in json.loads(request.content):
            return httpx.Response(200, headers={"request-id": "mock"}, json={
                "stop_reason": "end_turn", "content": [{"type": "text", "text": text}],
                "usage": {"input_tokens": tokens[0], "cache_read_input_tokens": 0, "output_tokens": tokens[1]},
            })
        return httpx.Response(200, headers={"x-request-id": "mock"}, json={
            "status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
            "usage": {"input_tokens": tokens[0], "input_tokens_details": {"cached_tokens": 0}, "output_tokens": tokens[1]},
        })

    return httpx.MockTransport(handle)


def main():
    parser = argparse.ArgumentParser(description="Шаги generate и verify задачи QA Studio", allow_abbrev=False)
    parser.add_argument("--task", required=True, help="идентификатор задачи tsk_…")
    parser.add_argument("--mock-answers", type=Path, help="файл подменённых ответов модели для режима mock")
    args = parser.parse_args()
    dsn = os.environ.pop("DATABASE_URL", "")
    if not dsn:
        parser.error("не задана переменная DATABASE_URL")
    try:
        repositories = reader.Repositories.from_environment()
    except ChangesError as exc:
        parser.error(str(exc))
    transport = mock_transport(load_mock(args.mock_answers)) if args.mock_answers else None
    try:
        task = asyncio.run(process(Context(dsn, repositories, transport), args.task))
    except psycopg.Error as error:
        print(f"Ошибка PostgreSQL ({error.sqlstate or 'нет соединения'})", file=sys.stderr)
        return 1
    if task is None:
        print("Задача не ожидает шагов generate и verify или занята другим исполнителем.", file=sys.stderr)
        return 2
    print(json.dumps({key: getattr(task, key) for key in ("id", "status", "step", "reason", "test_id", "version")},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
