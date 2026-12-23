import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psycopg
from psycopg.types.json import Jsonb

from apps.qa.changes import reader
from apps.qa.changes.reader import ChangesError
from apps.qa.runner import files as safety
from apps.qa.runner import generate as files
from apps.qa.runner import protocol
from apps.qa.runner.research import CLARIFICATIONS, plan_error
from app import actions, model_calls, planner, queries
from app.db import access_timeout, many, one
from app.errors import Error

LEASE = "15 seconds"
TICK = 0.5
MAX_TOKENS = 8000
RESEARCH_TOKENS = 12000
REASON_LIMIT = 2000
RESEARCH_TRIES = 3
STEPS = ("research", "generate", "verify")
FLOW = ("research", "generate", "verify", "start")
START_ERRORS = ("quota_exceeded", "paid_operations_stopped")
NULLABLE = {"type": ["string", "null"]}
LEVEL = {"type": "object", "additionalProperties": False, "required": ["role", "name"],
         "properties": {"role": {"type": "string"}, "name": NULLABLE}}
TARGET = {"anyOf": [{"type": "null"}, {
    "type": "object", "additionalProperties": False, "required": ["role", "name", "scope"],
    "properties": {"role": {"type": "string"}, "name": {"type": "string"}, "scope": {"type": "array", "items": LEVEL}},
}]}
OPERATION = {
    "type": "object", "additionalProperties": False,
    "required": ["action", "target", "value", "option", "key", "expected", "criterion"],
    "properties": {
        "action": {"type": "string", "enum": list(protocol.ACTIONS)}, "target": TARGET, "value": NULLABLE,
        "option": NULLABLE, "key": NULLABLE, "expected": {"type": ["string", "boolean", "null"]}, "criterion": NULLABLE,
    },
}
RESEARCH_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["operations"],
    "properties": {"operations": {"type": "array", "items": OPERATION}},
}
DESCRIPTIONS = {
    "open": "открыть чат и дождаться сеанса и каталога моделей; только первым шагом всей последовательности.",
    "reload": "обновить вкладку и дождаться того же.",
    "click": "нажать кнопку, переключатель, вкладку, ссылку, пункт списка или открыть combobox.",
    "fill": "ввести value из data в поле.",
    "press": "нажать key Enter или Escape в поле «Название диалога».",
    "select": "выбрать в combobox пункт option из data по точной подписи.",
    "visible": "элемент есть на странице.",
    "hidden": "элемент отсутствует на странице.",
    "text": "точный текст элемента равен expected из data; у combobox это подпись выбранного пункта.",
    "value": "значение поля ввода равно expected из data.",
    "checked": "переключатель выбран, если expected = true.",
    "optionsEqualCatalog": "группа «Текстовые модели» в combobox «Модель» совпадает с GET /api/models той же загрузки "
                           "страницы.",
    "send": "нажать кнопку «Отправить» один раз и отправить текст из поля «Сообщение».",
    "replyReceived": "задание чата завершено, непустой текст ответа из API показан в области «Ответ ассистента».",
}
FIELDS = ("target", "value", "option", "key", "expected", "criterion")
ROLE_RULE = "Операция с ролью target вне её списка отклоняется: выбранный пункт combobox проверяет text, а не value."
ELEMENT_RULE = "Элемент задаётся role и точным name. Если name повторяется, scope перечисляет родительские области."
SEND_RULE = (
    "Сообщение отправляет только операция send. Нажатие «Отправить» и Enter в поле «Сообщение» запрещены. send и "
    "replyReceived разрешены, только если критерий требует получить ответ чата на сообщение. Тогда последовательность "
    "заканчивается четырьмя операциями: fill в textbox «Сообщение», value того же поля с тем же текстом, send, "
    "replyReceived. При исследовании send и replyReceived не отправляют сообщение и не ждут ответа."
)
PERSIST_RULE = (
    "Сохранение состояния проверяется так: если исходное значение есть в data, проверить исходное значение до "
    "изменения, иначе не добавлять эту проверку; изменить значение на другое значение, проверить значение до reload, "
    "reload, проверить установленное значение после reload. Проверка до reload и проверка после reload совпадают: это "
    "одна и та же операция утверждения. После reload значение не устанавливается заново. Если по критерию reload "
    "возвращает исходное значение, после reload проверяется исходное значение."
)
SHARED_RULES = (ROLE_RULE, ELEMENT_RULE, SEND_RULE, PERSIST_RULE)


def roles(action):
    allowed = protocol.ACTIONS[action][1]
    return f" Роль target: {', '.join(allowed)}." if allowed else ""


OPERATIONS = tuple(
    f"{action}: {text} Поля: {', '.join(protocol.ACTIONS[action][0]) or 'нет'}.{roles(action)}"
    for action, text in DESCRIPTIONS.items()
) + (
    "Поля, которых нет в списке полей операции, равны null. Непустое поле вне списка отклоняется.",
    f"Утверждения: {', '.join(protocol.ASSERTIONS)}. Только у утверждения есть поле criterion, оно равно id критерия. "
    f"Действия {', '.join(action for action in protocol.ACTIONS if action not in protocol.ASSERTIONS)} не имеют "
    "criterion.",
    *SHARED_RULES,
)
ARGUMENTS = {"assertion": "id утверждения a<номер шага>", "criterion": "id критерия", "target": "target",
             "value": "value", "option": "option", "key": "key", "expected": "expected"}
METHODS = tuple(
    f"chat.{files.METHODS[action][0]}({', '.join(ARGUMENTS[name] for name in files.METHODS[action][1])}): "
    f"операция {action}, {text}{roles(action)}"
    for action, text in DESCRIPTIONS.items()
) + SHARED_RULES
RESEARCH_PROMPT = """Ты предлагаешь последовательность операций для исследования интерфейса чата vibe-chat в QA Studio.
Верни один объект по схеме. operations содержит от 1 до 20 операций из списка operations, первая операция open.
Роль target каждой операции входит в список ролей этой операции из operations.
Используй только роли и точные имена элементов из product и clarification.elements. Значения value, option и
expected для text и value бери только из data. Поля, которых нет в списке полей операции, равны null. scope пуст, если имя
элемента уникально. Ожидаемый результат бери только из criteria, а не из наблюдений. Последовательность выполняет
ключевое действие каждого критерия и после него проверяет ожидаемый результат.
Если clarification не равно null, операция clarification.operation не выполнена по причине clarification.reason.
Операции до неё уже выполнены. Тогда верни операции, которые заменяют её и все следующие шаги, с уточнённой областью
scope или другим элементом из clarification.candidates и clarification.elements. Не повторяй open и выполненные
операции. Если previous не равно null, предыдущая попытка отклонена по указанной причине: исправь
последовательность. Причина отклонения перечисляет нарушения через «; »: исправь каждое из них."""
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
Данные содержат только file с текстом теста, criteria с подтверждёнными критериями, data со значениями плана и methods
с правилами методов объекта chat. Других сведений нет. Имя ключа data в критерии означает значение этого ключа.
Методы объекта chat задаёт доверенная фикстура. Каждая строка methods называет метод, его аргументы, операцию
исследования, которую он выполняет, и допустимые роли target. По этим же правилам создан файл: не требуй метод,
роль или проверку, которые правила methods запрещают или не требуют.
До сверки код проверил формат файла, значения из data и наличие утверждений. Соответствие действий критерию код не
проверил: если критерий требует обновить вкладку, сравнить список с каталогом или получить ответ чата, убедись, что в
файле есть нужный метод, а утверждение стоит после него. Для сохранения состояния одинаковое утверждение стоит до и после
reload и ожидает установленное значение, а не исходное.
Для каждого критерия из criteria верни id, checked и короткое reason. checked = true, только если тест выполняет
ключевое действие критерия и после него проверяет ожидаемый результат именно того элемента и значения, которые указаны
в критерии. Ожидание должно следовать из критерия, а не из наблюдения.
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
        except files.Rejected as error:
            await conn.execute("UPDATE qa.researches SET rejection = %s WHERE id = %s",
                               (model_calls.rejection(error.code, str(error)), research["id"]))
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
    if decision["review_ok"] is False and (await one(conn, """
        SELECT count(*) AS total FROM qa.tests WHERE task_id = %s AND plan_version = %s AND review_ok = false
    """, (task.id, task.plan_version)))["total"] == 1:
        await conn.execute("UPDATE qa.tasks SET test_id = NULL WHERE id = %s", (task.id,))
        await step_changed(conn, task, "research", "Сверка отклонила тест. Исследование повторяется с причиной отказа.")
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
        if unsafe(content.decode(errors="replace"), plan["criteria"], plan["data"], test["assertions"],
                  test["observations"]):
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
            data={"file": content.decode(), "criteria": plan["criteria"], "data": plan["data"],
                  "methods": list(METHODS)},
            validate=answer_check(plan),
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


def operation_error(op, reason, data):
    roles = protocol.ACTIONS[op["action"]][1]
    target = op.get("target")
    if reason == "invalid_role" and isinstance(target, dict) and target.get("role") not in roles:
        return f"{reason}: {op['action']} допускает роль target {', '.join(roles)}, получена {target.get('role')}"
    if reason == "not_in_plan":
        names = [name for name in ("value", "option") if name in op]
        names += ["expected"] if op["action"] in ("text", "value") else []
        missing = [name for name in names if op[name] not in data]
        if missing:
            return f"{reason}: {missing[0]} «{op[missing[0]]}» нет в data плана"
    return reason


def sequence_errors(steps, plan, task_id):
    errors = []
    if len(steps) > protocol.LIMITS["operations"]:
        errors.append(f"вместе с выполненными операциями больше {protocol.LIMITS['operations']} шагов")
    if any(op["action"] == "open" for op in steps[1:]):
        errors.append("open допускается только первым шагом, ответ на уточнение не повторяет open и выполненные операции")
    try:
        found = list(files.violations(steps, plan, files.assertions(steps), files.task_scenario(plan, task_id)))
    except files.Rejected as error:
        found = [error]
    return errors + [f"последовательность не проверяет критерий ({error.code}): {error}" for error in found]


def operations_check(plan, task_id, prefix=()):
    known = SimpleNamespace(criteria=frozenset(item["id"] for item in plan["criteria"]),
                            data=frozenset(plan["data"].values()))

    def normalize(answer):
        result, errors = [], []
        for item in answer["operations"]:
            names = protocol.ACTIONS[item["action"]][0]
            op = {"action": item["action"]}
            for name in FIELDS:
                if name in names:
                    op[name] = item[name]
                elif item[name] is not None:
                    errors.append(f"лишнее поле {name} в операции {item['action']}")
            if isinstance(op.get("target"), dict):
                target = {"role": op["target"]["role"], "name": op["target"]["name"]}
                if op["target"]["scope"]:
                    target["scope"] = [{key: level[key] for key in ("role", "name") if level[key] is not None}
                                       for level in op["target"]["scope"]]
                op["target"] = target
            result.append(op)
        valid = 1 <= len(result) <= protocol.LIMITS["operations"]
        if not valid:
            errors.append("число операций вне пределов")
        rejected = {}
        for index, op in enumerate(result, 1):
            if reason := plan_error(op, known):
                rejected.setdefault(operation_error(op, reason, known.data), []).append(str(index))
        for reason, indexes in rejected.items():
            numbers = ", ".join(indexes)
            errors.append(f"операция {numbers} отклонена: {reason}" if len(indexes) == 1
                          else f"операции {numbers} отклонены: {reason}")
            valid = False
        if valid:
            errors += sequence_errors([*prefix, *result], plan, task_id)
        if errors:
            raise ChangesError("invalid_response", "; ".join(dict.fromkeys(model_calls.masked(item) for item in errors)))
        return result

    def check(answer):
        normalize(answer)
    return normalize, check


async def research_data(conn, context, task, plan, clarification=None):
    try:
        product = (await asyncio.to_thread(reader.read_catalog, context.repositories, plan["test_sha"]))["product"]
    except ChangesError:
        return None
    previous = None
    if clarification is None:
        last = await one(conn, """
            SELECT r.outcome, r.reasons, t.status AS test_status, t.review_reason
            FROM qa.researches r LEFT JOIN qa.tests t ON t.research_id = r.id
            WHERE r.task_id = %s AND r.plan_version = %s AND r.handled_at IS NOT NULL
            ORDER BY r.finished_at DESC, r.id DESC LIMIT 1
        """, (task.id, task.plan_version))
        if last and last["test_status"] == "rejected":
            previous = {"reason": last["review_reason"]}
        elif last and last["outcome"] in ("failed", "blocked"):
            previous = {"reason": " ".join(last["reasons"])}
    return {
        "environment": plan["target"]["environment"], "criteria": plan["criteria"], "data": plan["data"],
        "product": product, "operations": list(OPERATIONS), "previous": previous, "clarification": clarification,
    }


async def executed_before(conn, research_id, number):
    rows = await many(conn, """
        SELECT p.operations AS proposal, c.number, c.request, c.operations
        FROM qa.researches r JOIN qa.proposals p ON p.id = r.proposal_id
        JOIN qa.clarifications c ON c.research_id = r.id AND c.number <= %s
        WHERE r.id = %s ORDER BY c.number
    """, (number, research_id))
    pending = rows[0]["proposal"] if rows else []
    for row in rows:
        done = pending[:row["request"]["index"] - row["number"]]
        if row["number"] == number:
            return done
        pending = done + (row["operations"] or [])
    return pending


async def unsaved_call(conn, task, before=None):
    return bool(await one(conn, """
        SELECT 1 FROM qa.model_calls m
        WHERE m.task_id = %s AND m.task_version = %s AND m.purpose = 'research' AND m.state = 'ok'
          AND (%s::bigint IS NULL OR m.id <= %s)
          AND NOT EXISTS (SELECT FROM qa.proposals p WHERE p.call_id = m.id)
          AND NOT EXISTS (SELECT FROM qa.clarifications c WHERE c.call_id = m.id)
    """, (task.id, task.version, before, before)))


async def research_lost(conn, task_id, lease_no, version):
    async with conn.transaction():
        task = await owned(conn, task_id, lease_no, "research")
        if task and task.version == version and await unsaved_call(conn, task) \
                and await model_calls.check_access(conn, task):
            await model_calls.fail(conn, task, "result_not_saved")


async def replan(conn, task, detail):
    plan = await one(conn, """
        UPDATE qa.plans SET status = 'superseded'
        WHERE task_id = %s AND version = %s AND status IN ('proposed', 'approved') RETURNING version
    """, (task.id, task.plan_version))
    if plan:
        await actions.event(conn, None, task.id, "plan_changed", f"{task.id}/{plan['version']}", "superseded", detail)
    await conn.execute("""
        UPDATE qa.tasks SET status = 'planning', step = 'plan', plan_version = NULL, test_id = NULL, reason = NULL,
               question = NULL, version = version + 1, updated_at = clock_timestamp() WHERE id = %s
    """, (task.id,))
    await actions.event(conn, None, task.id, "task_changed", task.id, "planning", detail)


async def current_target(conn, environment):
    async with access_timeout():
        return await one(conn, """
            SELECT environment, version_no, commit_sha, base_sha, release_ref
            FROM environments.current() WHERE environment = %s
        """, (environment,))


def research_guard(context, lease_no, kind, key):
    baseline = {}

    async def check(conn, task):
        row = await one(conn, """
            SELECT lease_no = %s AND lease_until > clock_timestamp() AS live FROM qa.tasks WHERE id = %s
        """, (lease_no, task.id))
        if "call" not in baseline:
            baseline["call"] = (await one(conn, "SELECT coalesce(max(id), 0) AS id FROM qa.model_calls WHERE task_id = %s",
                                          (task.id,)))["id"]
        if not (row and row["live"]) or task.mode != context.mode or task.cancel \
                or (task.status, task.step) != ("generating", "research") \
                or await unsaved_call(conn, task, baseline["call"]):
            return False
        if kind == "proposal":
            return not await one(conn, """
                SELECT 1 FROM qa.researches WHERE task_id = %s AND status IN ('waiting', 'running')
                UNION ALL SELECT 1 FROM qa.proposals WHERE task_id = %s AND id > %s
            """, (task.id, task.id, key))
        return bool(await one(conn, """
            SELECT 1 FROM qa.clarifications c JOIN qa.researches r ON r.id = c.research_id
            WHERE c.research_id = %s AND c.number = %s AND c.status = 'pending' AND r.status = 'running'
        """, key))
    return check


async def research_step(conn, context, task_id, lease_no):
    async with conn.transaction():
        task = await owned(conn, task_id, lease_no, "research")
        if not task or not await model_calls.check_access(conn, task):
            return False
        if task.mode != context.mode:
            await model_calls.fail(conn, task, "model_configuration")
            return False
        plan = await approved_plan(conn, task)
        if not plan:
            await model_calls.fail(conn, task, "plan_not_approved")
            return False
        active = await one(conn, """
            SELECT r.id, c.number, c.request FROM qa.researches r
            LEFT JOIN qa.clarifications c ON c.research_id = r.id AND c.status = 'pending'
            WHERE r.task_id = %s AND r.status IN ('waiting', 'running')
        """, (task_id,))
        clarification = None
        if active:
            if active["number"] is None:
                return False
            clarification = active
        else:
            latest = await one(conn, """
                SELECT r.id, r.outcome, r.reasons, r.proposal_id FROM qa.researches r
                WHERE r.task_id = %s AND r.plan_version = %s AND r.status = 'finished' AND r.handled_at IS NULL
                  AND NOT EXISTS (SELECT FROM qa.tests t WHERE t.research_id = r.id)
                ORDER BY r.finished_at DESC, r.id DESC LIMIT 1
            """, (task_id, task.plan_version))
            if latest:
                await conn.execute("UPDATE qa.researches SET handled_at = clock_timestamp() WHERE id = %s",
                                   (latest["id"],))
                outcome = latest["outcome"]
                if outcome == "done":
                    await step_changed(conn, task, "generate", "Исследование завершено, создаётся файл теста.")
                    return True
                if outcome == "replan":
                    await replan(conn, task, "Версия среды изменилась до исследования. Нужен новый план и подтверждение.")
                    return False
                if outcome in ("failed", "blocked"):
                    await model_calls.fail(conn, task, f"research_{outcome}")
                    return False
            proposal = await one(conn, """
                SELECT p.id, count(r.id) AS tries,
                       count(r.id) FILTER (WHERE r.status <> 'finished' OR r.outcome <> 'interrupted') AS used
                FROM qa.proposals p LEFT JOIN qa.researches r ON r.proposal_id = p.id
                WHERE p.task_id = %s AND p.plan_version = %s GROUP BY p.id ORDER BY p.id DESC LIMIT 1
            """, (task_id, task.plan_version))
            if proposal and not proposal["used"]:
                if proposal["tries"] < RESEARCH_TRIES:
                    return False
                await conn.execute("""
                    INSERT INTO qa.proposals (task_id, plan_version, source_id, operations)
                    SELECT task_id, plan_version, coalesce(source_id, id), operations FROM qa.proposals WHERE id = %s
                """, (proposal["id"],))
                await model_calls.fail(conn, task, "research_interrupted")
                return False
            target = await current_target(conn, plan["target"]["environment"])
            if target != plan["target"]:
                await replan(conn, task, "Версия среды изменилась до исследования. Нужен новый план и подтверждение.")
                return False
        if await unsaved_call(conn, task):
            await model_calls.fail(conn, task, "result_not_saved")
            return False
        baseline = (await one(conn, "SELECT coalesce(max(id), 0) AS id FROM qa.proposals WHERE task_id = %s",
                              (task_id,)))["id"]
    request = clarification and {key: value for key, value in clarification["request"].items()}
    data = await research_data(conn, context, task, plan, request)
    if data is None:
        await fail(conn, task_id, lease_no, "research", "catalog_invalid", task.version)
        return False
    if unsafe(data) or protocol.LOGIN.search(json.dumps(data, ensure_ascii=False)):
        await fail(conn, task_id, lease_no, "research", "unsafe_content", task.version)
        return False
    prefix = () if clarification is None else await executed_before(conn, clarification["id"], clarification["number"])
    normalize, check = operations_check(plan, task_id, prefix)

    async def apply(conn, current, answer, call):
        operations = Jsonb(normalize(answer))
        if clarification is None:
            await conn.execute("""
                INSERT INTO qa.proposals (task_id, plan_version, call_id, operations) VALUES (%s, %s, %s, %s)
            """, (task_id, current.plan_version, call["id"], operations))
            detail = "Предложены операции исследования. Ожидается браузер."
        else:
            await conn.execute("""
                UPDATE qa.clarifications SET status = 'answered', operations = %s, call_id = %s,
                       answered_at = clock_timestamp()
                WHERE research_id = %s AND number = %s AND status = 'pending'
            """, (operations, call["id"], clarification["id"], clarification["number"]))
            detail = f"Получено уточнение {clarification['number']} из {CLARIFICATIONS}."
        await actions.event(conn, None, task_id, "task_changed", task_id, "generating", detail)

    key = baseline if clarification is None else (clarification["id"], clarification["number"])
    try:
        await model_calls.call_model(
            conn, "research", task_id, task.author.id, RESEARCH_PROMPT, RESEARCH_SCHEMA, RESEARCH_TOKENS, data=data,
            validate=check, transport=context.transport, version=task.version,
            guard=research_guard(context, lease_no, "proposal" if clarification is None else "clarification", key),
            apply=apply,
        )
    except Error as exc:
        if exc.code == "access_unavailable":
            raise
        if exc.code not in ("decision_not_allowed", "result_not_saved"):
            await fail(conn, task_id, lease_no, "research", exc.code, task.version)
        else:
            await research_lost(conn, task_id, lease_no, task.version)
    return False


class LeaseLost(Exception):
    pass


class AccessLost(Exception):
    pass


async def author_current(conn, task_id):
    async with access_timeout():
        row = await one(conn, """
            SELECT s.state = 'active' AND NOT s.is_test AND s.suspension_seq = t.suspension_seq AS current
            FROM qa.tasks t JOIN qa.profiles p ON p.id = t.author_id
            LEFT JOIN LATERAL access.account_status(p.account_id) s ON true WHERE t.id = %s
        """, (task_id,))
    return bool(row and row["current"])


async def start(conn, task_id, lease_no):
    try:
        return await start_once(conn, task_id, lease_no)
    except LeaseLost:
        return False


async def start_once(conn, task_id, lease_no):
    async with conn.transaction():
        task = await owned(conn, task_id, lease_no, "start")
        if not task or not await model_calls.check_access(conn, task):
            return False
        plan = await approved_plan(conn, task)
        test = await one(conn, """
            SELECT t.id, t.task_id, t.plan_version, t.status, t.scenario_id, t.file_sha256, t.content,
                   t.structure_ok, t.review_ok, v.structure_ok AS checked_structure, v.review_ok AS checked_review
            FROM qa.tests t LEFT JOIN qa.verifications v
              ON v.task_id = t.task_id AND v.plan_version = t.plan_version AND v.file_sha256 = t.file_sha256
            WHERE t.id = %s
        """, (task.test_id,))
        if not plan or not test or test["task_id"] != task.id or test["plan_version"] != task.plan_version \
                or test["status"] != "verified" or not (test["structure_ok"] and test["review_ok"]) \
                or not (test["checked_structure"] and test["checked_review"]) or not test["content"] \
                or files.digest(test["content"]) != test["file_sha256"]:
            await model_calls.fail(conn, task, "test_invalid")
            return False
        author = SimpleNamespace(actor=task.author, suspension_seq=(await one(conn, """
            SELECT suspension_seq FROM qa.tasks WHERE id = %s
        """, (task.id,)))["suspension_seq"])
        run_id = "run_" + uuid4().hex
        try:
            async with conn.transaction():
                await actions.enqueue(conn, author, run_id, test["id"], Jsonb(plan["target"]), test["scenario_id"])
                await conn.execute("INSERT INTO qa.explanations (run_id, task_id) VALUES (%s, %s)", (run_id, task.id))
                if not await one(conn, """
                    SELECT 1 FROM qa.tasks WHERE id = %s AND lease_no = %s AND lease_until > clock_timestamp()
                """, (task.id, lease_no)):
                    raise LeaseLost
                if not await author_current(conn, task.id):
                    raise AccessLost
        except AccessLost:
            await model_calls.check_access(conn, task)
            return False
        except Error as exc:
            if exc.code not in START_ERRORS:
                raise
            await model_calls.fail(conn, task, exc.code)
            return False
        await conn.execute("""
            UPDATE qa.tasks SET status = 'ready', step = NULL, first_run_id = %s, version = version + 1,
                   updated_at = clock_timestamp(), lease_until = NULL WHERE id = %s
        """, (run_id, task.id))
        await actions.event(conn, None, task.id, "run_created", run_id, "queued", "Первый запуск от имени автора.")
        await actions.event(conn, None, task.id, "task_changed", task.id, "ready", "Тест сохранён, создан первый запуск.")
        return True


async def flow(conn, context, task_id, lease_no):
    for _ in FLOW:
        task = await queries.task(conn, task_id)
        if task.status != "generating" or task.step not in FLOW:
            return
        step = {"research": lambda: research_step(conn, context, task_id, lease_no),
                "generate": lambda: generate(conn, task_id, lease_no),
                "verify": lambda: verify(conn, context, task_id, lease_no),
                "start": lambda: start(conn, task_id, lease_no)}[task.step]
        if not await step():
            return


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
