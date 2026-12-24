import argparse
import asyncio
import json
import os
import re
import signal
import sys
import threading
from contextlib import suppress
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from apps.qa.changes import reader
from apps.qa.changes.reader import ChangesError
from apps.qa.changes.rules import select_checks
from apps.qa.runner import checks
from app import actions, explain, github, model_calls, publisher, queries
from app.db import access_timeout, many, one
from app.errors import Error
from app.schemas import Plan

JOBS = 3
EXPLAIN_JOBS = 1
LEASE = "15 seconds"
BACKOFF = "5 seconds"
CHECK_SECONDS = 5
TICK = 0.5
MAX_TOKENS = 12000
TEXT_LIMIT = 1000
VALUE_LIMIT = 200
ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
SOURCES = ("text", "answer", "catalog")
PURPOSES = ("plan", "research", "verify", "explain")
MODEL_CHOICES = {
    "model-reload": re.compile(r"\b(?:обнов|перезагру)|\bf5\b"),
    "model-session-boundary": re.compile(
        r"\b(?:смен|друг|втор)\w*\s+(?:\w+\s+)?(?:пользовател|аккаунт)"
        r"|\b(?:выход|вход)(?:а|е|ом)?\b|\b(?:выйти|войти)\b|\b(?:выйд|войд)"
    ),
}
MODEL_QUESTION = "После какого действия проверять выбранную модель?"
VALUE_QUESTION = "Какое точное значение использовать в действии «{}»?"
OPTION = re.compile(r"\b(?:перв|втор)|\b[12]\b")
CHANGE_REASONS = (
    "commit_missing", "not_commit", "invalid_sha", "invalid_target", "catalog_missing", "catalog_invalid",
    "catalog_duplicate", "git_failed", "repository_invalid", "repository_not_registered",
)
FETCH = threading.Lock()

STRING = {"type": "string"}
NULLABLE = {"type": ["string", "null"]}
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "question", "options", "scenario_id", "criteria", "data", "additions"],
    "properties": {
        "kind": {"type": "string", "enum": ["question", "unsupported", "plan"]},
        "question": NULLABLE,
        "options": {"type": "array", "items": STRING},
        "scenario_id": NULLABLE,
        "criteria": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["id", "source", "requirement", "precondition", "action", "expected", "scope", "author_data"],
            "properties": {
                "id": STRING, "source": {"type": "string", "enum": list(SOURCES)}, "requirement": STRING,
                "precondition": STRING, "action": STRING, "expected": STRING, "scope": STRING,
                "author_data": {"type": "array", "items": STRING},
            },
        }},
        "data": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "value"],
            "properties": {"name": STRING, "value": STRING},
        }},
        "additions": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["scenario_id", "reason"],
            "properties": {"scenario_id": STRING, "reason": STRING},
        }},
    },
}
RULES = """Ты составляешь план проверки чата vibe-chat для QA Studio.
Верни один объект по схеме.
Ключевое действие и ожидаемый результат задаёт только автор: текст задачи, его ответы и правки в history. Каталог,
описание продукта, список required и прежние редакции плана в history выбор автора не выражают. Сценарии из required
выполняются в регрессе в любом случае, и это не означает, что автор выбрал их действие.
Поле kind = "question", если из текста и ответов автора нельзя определить ключевое действие или ожидаемый результат.
Так бывает, когда текст без названного действия подходит к нескольким сценариям каталога, в том числе к сценариям из
required. Тогда question содержит один вопрос о недостающем действии или результате, options содержит от 2 до 6
вариантов ответа из каталога и описания продукта, по одному на каждое подходящее действие, остальные массивы пусты,
scenario_id = null. Не выбирай вариант за автора.
%(support)s
Поле kind = "plan", если из текста и ответов автора однозначно следуют ключевое действие и ожидаемый результат. Тогда
question = null и options пуст. criteria содержит от 1 до 5 критериев с уникальными id из строчных латинских букв,
цифр, - и _. source равен text, answer или catalog. Критерий содержит только условия из текста и ответов автора и из
критерия выбранного сценария каталога, которые проверяются %(means)s.
Критерий сохраняет названные автором границы. Не добавляй сетевые запросы, ответы ассистента, состояние сервера
и другие следствия, которых автор не называл.
%(values)s Имена в data
состоят из строчных латинских букв, цифр и _. Логины и пароли в data не добавляй: тестовых пользователей выдаёт
исполнитель. scenario_id равен идентификатору сценария каталога с trigger = task или rules, который проверяет задача,
либо null для нового сценария.
Сценарий с trigger = separate_task выбирай в scenario_id, только если автор просит проверить, что чат отвечает на
сообщение. Тогда criteria содержит ровно один критерий: отправить одно сообщение и получить завершённый ответ на
странице. data содержит текст сообщения, который назвал автор, а если автор его не назвал, подбери короткий
синтетический текст. Требования к содержанию, правильности или качеству ответа дают kind = "unsupported".
additions может содержать только сценарии из candidates с непустым обоснованием reason.
Убрать обязательную проверку нельзя. Не добавляй в additions сценарии с trigger = separate_task."""
PROMPT = RULES % {
    "support": """Проверка поддерживается, если её ключевое действие и ожидаемый результат выражает последовательность операций из
operations над элементами из product. Готовый сценарий каталога для этого не нужен. Последовательность начинается с
открытого чата, в который вошёл тестовый пользователь; другие экраны достигаются операциями, например нажатием
кнопки «Выйти».
Поле kind = "unsupported", только если названную автором проверку нельзя выразить операциями из operations или она
оценивает качество ответа модели. Тогда question объясняет, какой операции или какого элемента не хватает, options
содержит до 6 близких проверок, которые выразимы операциями из operations, либо пуст, остальные массивы пусты,
scenario_id = null.""",
    "means": "операциями из operations",
    "values": """data содержит синтетические значения для операций: вводимый текст, подпись пункта, ожидаемое значение.
author_data критерия перечисляет имена из data, значения которых должен назвать автор: это значения, которые
ключевое действие берёт из продукта, а описания продукта для них недостаточно, например подпись пункта списка.
Значение, которое создаёт сам тест, например вводимый текст или новое название, синтетическое: подбери его сам и в
author_data не включай. Если автор не назвал значение из author_data, не придумывай его и не добавляй в data.""",
}
AGENT_PROMPT = RULES % {
    "support": """Проверка поддерживается, если её можно выполнить в браузере на странице чата: действия пользователя и всё, что видно
на странице. Тест пишет агент Playwright, готовый сценарий каталога и описание элемента в product для этого не нужны.
Проверка начинается с открытого чата, в который вошёл тестовый пользователь.
Поле kind = "unsupported", только если названную автором проверку нельзя выполнить в браузере на странице чата,
например она требует доступа к серверу, базе или коду, либо если она оценивает качество ответа модели. Тогда question
объясняет причину, options содержит до 6 близких проверок, которые можно выполнить в браузере, либо пуст, остальные
массивы пусты, scenario_id = null.""",
    "means": "в браузере",
    "values": """data содержит синтетические значения для теста: вводимый текст, подпись пункта, ожидаемое значение. Число, которое
назвал автор, перенеси в критерий и в data без изменения. Значение в data не длиннее 200 символов: вместо длинной
строки укажи её длину числом, саму строку создаст тест. Вводимый текст и новые названия подбери сам. Если для проверки
нужна неизвестная подпись элемента, опиши элемент в критерии: агент найдёт его на странице. author_data всегда пуст.""",
}


def by_agents():
    return checks.TEST_AUTHOR == "agents"


def plain(value, limit=TEXT_LIMIT):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or CONTROL.search(value.replace("\n", " ")):
        raise ChangesError("invalid_response", "неверная строка ответа")
    return value.strip()


def compose(kind, text, options):
    if not options:
        return text
    title = "Варианты ответа:" if kind == "question" else "Близкие проверки, которые можно выполнить:"
    return "\n".join([text, "", title, *(f"- {option}" for option in options)])


def mentions(text, groups):
    return any(group.search((text or "").casefold()) for group in groups)


def boundary_chosen(task):
    groups = list(MODEL_CHOICES.values())
    return mentions(task.text, groups) or any(
        mentions(item.text, groups) or (item.action == "answer" and OPTION.search(item.text.casefold())
                                        and all(mentions(item.question, [group]) for group in groups))
        for item in task.history
    )


def folded(text):
    return " ".join((text or "").casefold().split())


def interpret(answer, changes, candidates, task):
    kind = answer["kind"]
    if kind != "plan":
        options = [plain(option, VALUE_LIMIT) for option in answer["options"]]
        if answer["criteria"] or answer["data"] or answer["additions"] or answer["scenario_id"] is not None \
                or len(options) > 6 or len(set(options)) != len(options) or (kind == "question" and len(options) < 2):
            raise ChangesError("invalid_response", "вопрос или объяснение не по правилам")
        return {"kind": kind, "question": compose(kind, plain(answer["question"]), options)}
    criteria = answer["criteria"]
    if answer["question"] is not None or answer["options"] or not 1 <= len(criteria) <= 5:
        raise ChangesError("invalid_response", "план не по правилам")
    ids = [item["id"] for item in criteria]
    if len(set(ids)) != len(ids) or not all(ID.fullmatch(value) for value in ids):
        raise ChangesError("invalid_response", "неверные идентификаторы критериев")
    wanted = [item["author_data"] for item in criteria]
    if not all(len(keys) <= 10 and all(NAME.fullmatch(key) for key in keys) for keys in wanted):
        raise ChangesError("invalid_response", "неверные имена author_data")
    criteria = [{key: item[key] if key in ("id", "source") else plain(item[key]) for key in item if key != "author_data"}
                for item in criteria]
    names = [item["name"] for item in answer["data"]]
    if len(names) > 10 or len(set(names)) != len(names) or not all(NAME.fullmatch(name) for name in names):
        raise ChangesError("invalid_response", "неверные имена данных")
    data = {item["name"]: plain(item["value"], VALUE_LIMIT) for item in answer["data"]}
    scenarios = {item["scenario_id"]: item for item in changes["catalog"]["scenarios"]}
    scenario = answer["scenario_id"]
    if scenario is not None and scenario not in scenarios:
        raise ChangesError("invalid_response", "сценарий задачи не из каталога")
    separate = scenario is not None and scenarios[scenario]["trigger"] == "separate_task"
    if separate and len(criteria) != 1:
        raise ChangesError("invalid_response", "для ответа чата нужен один критерий")
    additions = answer["additions"]
    added = [item["scenario_id"] for item in additions]
    if len(set(added)) != len(added) or not set(added) <= candidates - {scenario}:
        raise ChangesError("addition_rejected", "добавлять можно только ещё не обязательные сценарии")
    try:
        selection = select_checks(changes, scenario, separate, additions)
    except ChangesError as exc:
        if exc.code == "addition_rejected":
            raise
        raise ChangesError("invalid_response", str(exc)) from None
    if scenario in MODEL_CHOICES and set(MODEL_CHOICES) <= scenarios.keys() and not boundary_chosen(task):
        options = [plain(scenarios[name]["title"], VALUE_LIMIT) for name in MODEL_CHOICES]
        return {"kind": "question", "question": compose("question", MODEL_QUESTION, options)}
    named = folded(" ".join([task.text, *(item.text for item in task.history)]))
    for item, keys in zip(criteria, wanted):
        if not by_agents() and any(not data.get(key) or folded(data[key]) not in named for key in keys):
            return {"kind": "question", "question": VALUE_QUESTION.format(item["action"].rstrip("."))}
    checks, blocks = selection["checks"], selection["blocks_if_missing"]
    if scenario is None:
        checks.insert(1, {"scenario_id": task.id, "selection": "required",
                          "reason": "Новый тест задачи: сценария в каталоге нет.", "has_test": False})
        blocks.insert(1, task.id)
    return {"kind": kind, "criteria": criteria, "data": data, "checks": checks, "blocks": blocks,
            "rules_sha": selection["rules_sha"], "caveat": selection["answer_quality_caveat"]}


def dialog(task, plans):
    entries = []
    for item in task.history:
        entry = {"action": item.action, "text": item.text}
        if item.action == "answer":
            entry["question"] = item.question
        else:
            plan = plans.get(item.plan_version)
            entry["plan"] = plan and {"version": plan["version"], "criteria": plan["criteria"], "data": plan["data"]}
        entries.append(entry)
    return entries


def request_data(task, changes, required, candidates, plans):
    from app.generator import OPERATIONS
    history = changes["history"]
    return {
        "task": task.text,
        "history": dialog(task, plans),
        "environment": changes["target"]["environment"],
        "diff": {
            "known": changes["diff_known"], "reason": changes["diff_reason"], "paths": changes["paths"],
            "commits": [item["subject"] for item in history["commits"]] if history else None,
        },
        "catalog": [{key: item[key] for key in ("scenario_id", "title", "criterion", "trigger", "test_state", "preconditions")}
                    for item in changes["catalog"]["scenarios"]],
        "required": required,
        "candidates": sorted(candidates),
        "product": changes["product"],
    } | ({} if by_agents() else {"operations": list(OPERATIONS)})


def prepare(context, target, test_sha):
    with FETCH:
        for sha in (target["commit_sha"], target["base_sha"]):
            if sha:
                reader.fetch_commit(context.repositories, context.source, sha)
    return reader.read_changes(target, test_sha, context.repositories)


class Context:
    def __init__(self, dsn, repositories, source, transport, publishing=None, github=None):
        self.dsn = dsn
        self.repositories = repositories
        self.source = source
        self.transport = transport
        self.publishing = publishing
        self.github = github
        self.deferred = {}
        self.refreshed = {}
        self.mode = "mock" if isinstance(transport, httpx.MockTransport) else "live"


async def connect(dsn):
    return await psycopg.AsyncConnection.connect(
        dsn, autocommit=True, row_factory=dict_row, connect_timeout=5,
        options="-c timezone=UTC -c statement_timeout=2000 -c idle_in_transaction_session_timeout=15000",
    )


async def owned(conn, task_id, lease_no):
    row = await one(conn, """
        SELECT lease_no = %s AND lease_until > clock_timestamp() AS live FROM qa.tasks WHERE id = %s FOR UPDATE
    """, (lease_no, task_id))
    if not row or not row["live"]:
        return None
    task = await queries.task(conn, task_id)
    if task.status != "planning" or task.step != "plan" or task.cancel:
        return None
    return task


async def fail(conn, task_id, lease_no, reason, version=None):
    async with conn.transaction():
        task = await owned(conn, task_id, lease_no)
        if task and (version is None or task.version == version) and await model_calls.check_access(conn, task):
            await model_calls.fail(conn, task, reason)


async def begin(conn, context, task_id, lease_no):
    async with conn.transaction():
        task = await owned(conn, task_id, lease_no)
        if not task or not await model_calls.check_access(conn, task):
            return None, None, None
        if task.mode != context.mode:
            await model_calls.fail(conn, task, "model_configuration")
            return None, None, None
        if await one(conn, """
            SELECT 1 FROM qa.model_calls WHERE task_id = %s AND task_version = %s AND purpose = 'plan' AND state = 'ok'
        """, (task_id, task.version)):
            await model_calls.fail(conn, task, "result_not_saved")
            return None, None, None
        async with access_timeout():
            target = await one(conn, """
                SELECT environment, version_no, commit_sha, base_sha, release_ref
                FROM environments.current() WHERE environment = %s
            """, (task.target.environment,))
        catalog = await one(conn, "SELECT catalog_sha FROM qa.catalog")
        if target is None or catalog is None:
            await model_calls.fail(conn, task, "environment_unavailable" if target is None else "catalog_missing")
            return None, None, None
        if target != task.target.model_dump():
            await conn.execute("""
                UPDATE qa.tasks SET target = %s, version = version + 1, updated_at = clock_timestamp() WHERE id = %s
            """, (Jsonb(target), task_id))
            await actions.event(conn, None, task_id, "task_changed", task_id, "planning", "Версия среды прочитана заново.")
        revised = {item.plan_version for item in task.history if item.action == "revise"}
        plans = await many(conn, """
            SELECT version, criteria, data FROM qa.plans WHERE task_id = %s AND version = ANY(%s)
        """, (task_id, sorted(revised)))
        return await queries.task(conn, task_id), catalog["catalog_sha"], {row["version"]: row for row in plans}


def guard(context, lease_no):
    async def check(conn, task):
        row = await one(conn, """
            SELECT lease_no = %s AND lease_until > clock_timestamp() AS live FROM qa.tasks WHERE id = %s
        """, (lease_no, task.id))
        return bool(row and row["live"]) and task.mode == context.mode and (task.status, task.step) == ("planning", "plan") \
            and not task.cancel
    return check


async def save(conn, task_id, result, changes):
    if result["kind"] != "plan":
        await conn.execute("""
            UPDATE qa.tasks SET status = 'needs_input', step = NULL, question = %s, reason = NULL,
                   version = version + 1, updated_at = clock_timestamp(), lease_until = NULL WHERE id = %s
        """, (result["question"], task_id))
        detail = "Нужен ответ автора." if result["kind"] == "question" else "Проверка не поддерживается."
        await actions.event(conn, None, task_id, "task_changed", task_id, "needs_input", detail)
        return
    plan = await one(conn, """
        INSERT INTO qa.plans (task_id, version, status, target, test_sha, rules_sha, diff_known, criteria, checks,
                              data, blocks_if_missing, answer_quality_caveat)
        SELECT %s, coalesce(max(version), 0) + 1, 'proposed', %s, %s, %s, %s, %s, %s, %s, %s, %s
        FROM qa.plans WHERE task_id = %s RETURNING *
    """, (task_id, Jsonb(changes["target"]), changes["test_sha"], result["rules_sha"], changes["diff_known"],
          Jsonb(result["criteria"]), Jsonb(result["checks"]), Jsonb(result["data"]), result["blocks"],
          result["caveat"], task_id))
    Plan.model_validate(plan)
    await actions.event(conn, None, task_id, "plan_changed", f"{task_id}/{plan['version']}", "proposed", "Составлен план.")
    await conn.execute("""
        UPDATE qa.tasks SET status = 'awaiting_approval', step = NULL, plan_version = %s, question = NULL,
               reason = NULL, version = version + 1, updated_at = clock_timestamp(), lease_until = NULL
        WHERE id = %s
    """, (plan["version"], task_id))
    await actions.event(conn, None, task_id, "task_changed", task_id, "awaiting_approval", "Нужно подтверждение.")


async def plan_task(conn, context, task_id, lease_no):
    task, test_sha, plans = await begin(conn, context, task_id, lease_no)
    if not task:
        return
    target = task.target.model_dump()
    try:
        changes = await asyncio.to_thread(prepare, context, target, test_sha)
        base = select_checks(changes, None, False)
    except ChangesError as exc:
        await fail(conn, task_id, lease_no, exc.code if exc.code in CHANGE_REASONS else "catalog_invalid", task.version)
        return
    required = [item["scenario_id"] for item in base["checks"] if item["selection"] == "required"]
    candidates = {item["scenario_id"] for item in changes["catalog"]["scenarios"]
                  if item["trigger"] == "rules" and item["scenario_id"] not in required}
    data = request_data(task, changes, required, candidates, plans)

    async def apply(conn, current, answer, record):
        await save(conn, task_id, interpret(answer, changes, candidates, current), changes)

    try:
        await model_calls.call_model(
            conn, "plan", task_id, task.author.id, AGENT_PROMPT if by_agents() else PROMPT, SCHEMA, MAX_TOKENS, data=data,
            validate=lambda value: interpret(value, changes, candidates, task), transport=context.transport,
            version=task.version, guard=guard(context, lease_no), apply=apply,
        )
    except Error as exc:
        if exc.code == "access_unavailable":
            raise
        if exc.code not in ("decision_not_allowed", "result_not_saved"):
            await fail(conn, task_id, lease_no, exc.code, task.version)


async def job(context, task_id, lease_no, status="planning"):
    from app import generator
    async with await connect(context.dsn) as conn:
        backoff = False
        try:
            if status == "planning":
                await plan_task(conn, context, task_id, lease_no)
            else:
                await generator.flow(conn, context, task_id, lease_no)
        except (Error, psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable):
            backoff = True
            print(f"Шаг задачи {task_id} отложен: реестр или база недоступны.", file=sys.stderr)
        except Exception as error:
            print(f"Ошибка шага задачи {task_id}: {type(error).__name__}", file=sys.stderr)
            if status == "planning":
                await fail(conn, task_id, lease_no, "internal_error")
            else:
                task = await queries.task(conn, task_id)
                if task.step:
                    await generator.fail(conn, task_id, lease_no, task.step, "internal_error")
        finally:
            if not conn.closed:
                await conn.execute("""
                    UPDATE qa.tasks SET lease_until = CASE WHEN %s THEN clock_timestamp() + %s::interval END
                    WHERE id = %s AND lease_no = %s AND lease_until IS NOT NULL
                """, (backoff, BACKOFF, task_id, lease_no))


WAITING_BROWSER = """
    EXISTS (
        SELECT FROM qa.proposals p WHERE p.task_id = t.id AND p.plan_version = t.plan_version
          AND p.id = (SELECT max(q.id) FROM qa.proposals q WHERE q.task_id = t.id AND q.plan_version = t.plan_version)
          AND NOT EXISTS (SELECT FROM qa.researches r WHERE r.proposal_id = p.id
                          AND (r.status <> 'finished' OR r.outcome <> 'interrupted'))
          AND (SELECT count(*) FROM qa.researches r WHERE r.proposal_id = p.id) < 3
    ) AND NOT EXISTS (
        SELECT FROM qa.researches r WHERE r.task_id = t.id AND r.plan_version = t.plan_version
          AND r.status = 'finished' AND r.handled_at IS NULL
          AND NOT EXISTS (SELECT FROM qa.tests x WHERE x.research_id = r.id)
    )
"""
CLAIMABLE = f"""
    kind = 'text' AND (
        (status = 'planning' AND step = 'plan')
        OR (status = 'generating' AND step IN ('generate', 'verify', 'start'))
        OR (status = 'generating' AND step = 'research' AND CASE
            WHEN EXISTS (SELECT FROM qa.researches r WHERE r.task_id = t.id AND r.status IN ('waiting', 'running'))
            THEN EXISTS (SELECT FROM qa.researches r JOIN qa.clarifications c ON c.research_id = r.id
                         WHERE r.task_id = t.id AND r.status = 'running' AND c.status = 'pending')
            ELSE NOT ({WAITING_BROWSER}) END)
    )
"""


async def claim(conn, busy):
    return await one(conn, f"""
        UPDATE qa.tasks SET lease_no = nextval('qa.task_leases'), lease_until = clock_timestamp() + interval '{LEASE}'
        WHERE id = (
            SELECT id FROM qa.tasks t
            WHERE {CLAIMABLE} AND NOT id = ANY(%s) AND NOT (%s AND status = 'generating' AND step <> 'start')
              AND (lease_until IS NULL OR lease_until < clock_timestamp())
              AND NOT EXISTS (SELECT FROM qa.cancellations c WHERE c.task_id = t.id)
            ORDER BY updated_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
        ) RETURNING id, lease_no, status
    """, (list(busy), by_agents()))


async def renew(conn, jobs):
    if not jobs:
        return
    await conn.execute(f"""
        UPDATE qa.tasks SET lease_until = clock_timestamp() + interval '{LEASE}'
        WHERE lease_no = ANY(%s) AND lease_until > clock_timestamp() AND status IN ('planning', 'generating')
    """, ([lease for lease, _ in jobs.values()],))


async def check_waiting(conn):
    pending = await many(conn, """
        SELECT id FROM qa.tasks t
        WHERE kind = 'text' AND status IN ('planning', 'needs_input', 'awaiting_approval', 'generating', 'failed')
          AND NOT EXISTS (SELECT FROM qa.cancellations c WHERE c.task_id = t.id)
          AND NOT EXISTS (SELECT FROM qa.researches r WHERE r.task_id = t.id AND r.status IN ('waiting', 'running'))
          AND NOT EXISTS (SELECT FROM qa.agent_runs a WHERE a.task_id = t.id AND a.status IN ('waiting', 'running'))
        ORDER BY created_at, id
    """)
    for row in pending:
        async with conn.transaction():
            task = await queries.task(conn, row["id"], lock=True)
            if task.status not in ("ready", "cancelled") and not task.cancel:
                await model_calls.check_access(conn, task)


async def finish_cancellations(conn):
    pending = await many(conn, """
        SELECT t.id FROM qa.tasks t JOIN qa.cancellations c ON c.task_id = t.id
        WHERE t.kind = 'text' AND t.status NOT IN ('ready', 'cancelled')
          AND NOT EXISTS (SELECT FROM qa.researches r WHERE r.task_id = t.id AND r.status IN ('waiting', 'running'))
          AND NOT EXISTS (SELECT FROM qa.agent_runs a WHERE a.task_id = t.id AND a.status IN ('waiting', 'running'))
        ORDER BY t.created_at, t.id
    """)
    for row in pending:
        async with conn.transaction():
            task = await queries.task(conn, row["id"], lock=True)
            if task.cancel and task.status not in ("ready", "cancelled") and not await one(conn, """
                SELECT 1 FROM qa.researches WHERE task_id = %s AND status IN ('waiting', 'running')
                UNION ALL SELECT 1 FROM qa.agent_runs WHERE task_id = %s AND status IN ('waiting', 'running')
            """, (task.id, task.id)):
                await actions.finish_cancel(conn, task, task.cancel.reason)


async def explanation(context, item):
    async with await connect(context.dsn) as conn:
        try:
            await explain.process(conn, context, item)
        except Exception as error:
            print(f"Ошибка пояснения {item['run_id']}: {type(error).__name__}", file=sys.stderr)
            if not conn.closed and not conn.broken:
                with suppress(Error, psycopg.Error):
                    async with conn.transaction():
                        await explain.fail(conn, item["run_id"], "internal_error")


async def previews(context):
    loop = asyncio.get_running_loop()
    for run_id in [key for key, until in context.deferred.items() if until <= loop.time()]:
        del context.deferred[run_id]
    skipped = list(context.deferred)
    try:
        async with await connect(context.dsn) as conn:
            await publisher.expire_stale(conn)
            for _ in range(publisher.LIMIT):
                item = await publisher.claim(conn, skipped)
                if not item:
                    return
                skipped.append(item["run_id"])
                try:
                    await publisher.store(conn, item, await asyncio.to_thread(publisher.build_preview, context, item))
                except Exception as error:
                    context.deferred[item["run_id"]] = loop.time() + publisher.RETRY_SECONDS
                    code = error.code if isinstance(error, publisher.Deferred) else type(error).__name__
                    print(f"Просмотр публикации {item['run_id']} отложен: {code}.", file=sys.stderr)
                    if conn.broken:
                        return
    except Exception as error:
        print(f"Ошибка подготовки просмотров публикации: {type(error).__name__}", file=sys.stderr)


async def publications(context):
    try:
        async with await connect(context.dsn) as conn:
            for publication_id in await publisher.pending(conn):
                try:
                    await publisher.process(conn, context, publication_id)
                except Error as error:
                    print(f"Публикация {publication_id} отложена: {error.code}.", file=sys.stderr)
                    if error.code == "access_unavailable":
                        return
                except github.Denied as error:
                    print(f"Публикация {publication_id}: GitHub отклонил запрос, HTTP {error.status}.", file=sys.stderr)
                except github.Limited:
                    print(f"Публикация {publication_id} отложена: лимит запросов GitHub.", file=sys.stderr)
                except github.Unavailable:
                    print(f"Публикация {publication_id} отложена: GitHub не ответил.", file=sys.stderr)
                except Exception as error:
                    print(f"Публикация {publication_id} отложена: {type(error).__name__}.", file=sys.stderr)
                if conn.broken:
                    return
    except Exception as error:
        print(f"Ошибка обработки публикаций: {type(error).__name__}", file=sys.stderr)


async def serve(context, stop: asyncio.Event):
    async with await connect(context.dsn) as conn:
        if not (await one(conn, "SELECT pg_try_advisory_lock(hashtext('qa.planner')) AS free"))["free"]:
            raise SystemExit("Обработчик планирования уже работает.")
        await conn.execute("UPDATE qa.tasks SET lease_until = NULL WHERE lease_until IS NOT NULL AND status = 'planning'")
        jobs = {}
        explaining = {}
        previewing = None
        sending = None
        next_check = 0
        loop = asyncio.get_running_loop()
        try:
            while not stop.is_set():
                try:
                    if loop.time() >= next_check:
                        await model_calls.recover_calls(conn)
                        await explain.recover(conn, explaining)
                        await check_waiting(conn)
                        await finish_cancellations(conn)
                        if context.publishing and (previewing is None or previewing.done()):
                            previewing = asyncio.create_task(previews(context))
                        if sending is None or sending.done():
                            sending = asyncio.create_task(publications(context))
                        next_check = loop.time() + CHECK_SECONDS
                    await renew(conn, jobs)
                    for task_id in [key for key, (_, running) in jobs.items() if running.done()]:
                        _, running = jobs.pop(task_id)
                        if not running.cancelled() and running.exception():
                            error = running.exception()
                            print(f"Ошибка планирования {task_id}: {type(error).__name__}", file=sys.stderr)
                    for run_id in [key for key, running in explaining.items() if running.done()]:
                        explaining.pop(run_id)
                    while len(jobs) < JOBS and (row := await claim(conn, jobs)):
                        jobs[row["id"]] = (row["lease_no"], asyncio.create_task(
                            job(context, row["id"], row["lease_no"], row["status"])))
                    while len(explaining) < EXPLAIN_JOBS and (item := await explain.claim(conn, context.mode)):
                        explaining[item["run_id"]] = asyncio.create_task(explanation(context, item))
                except (Error, psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable):
                    print("Реестр или база недоступны. Повтор через секунду.", file=sys.stderr)
                    next_check = 0
                try:
                    await asyncio.wait_for(stop.wait(), TICK)
                except TimeoutError:
                    pass
        finally:
            running = [task for _, task in jobs.values()] + list(explaining.values()) + [
                task for task in (previewing, sending) if task]
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            if not conn.closed:
                with suppress(Error, psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable):
                    await model_calls.recover_calls(conn)
                with suppress(Error, psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable):
                    await explain.recover(conn)
                await conn.execute("SELECT pg_advisory_unlock(hashtext('qa.planner'))")


def load_mock(path: Path):
    try:
        if path.stat().st_size > 1048576:
            raise ValueError
        rules = json.loads(path.read_bytes())["rules"]
        if not isinstance(rules, list) or not rules:
            raise ValueError
        for rule in rules:
            if set(rule) - {"purpose"} != {"match", "answers"} or not isinstance(rule["match"], str) \
                    or not rule["match"].strip() or rule.get("purpose", "plan") not in PURPOSES \
                    or not isinstance(rule["answers"], list) or not rule["answers"]:
                raise ValueError
            for entry in rule["answers"]:
                if not isinstance(entry, dict) or (set(entry) - {"delay"}) not in ({"answer"}, {"status", "body"}) \
                        or not isinstance(entry.get("delay", 0), (int, float)):
                    raise ValueError
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise SystemExit("Файл подменённых ответов не найден или не соответствует формату.") from None
    return rules


def mock_transport(rules):
    used = [0] * len(rules)

    async def handle(request):
        body = json.loads(request.content)
        anthropic = "messages" in body
        data = json.loads(body["messages"][0]["content"] if anthropic else body["input"])
        purpose = "plan" if "task" in data else "research" if "clarification" in data \
            else "explain" if "failures" in data else "verify"
        if purpose == "plan":
            latest = (data["history"][-1]["text"] if data["history"] else data["task"]).casefold()
        else:
            latest = json.dumps(data["failures" if purpose == "explain" else "criteria"], ensure_ascii=False).casefold()
        index = next((i for i, rule in enumerate(rules) if rule.get("purpose", "plan") == purpose
                      and rule["match"].casefold() in latest), None)
        if index is None:
            return httpx.Response(404, json={"error": {"type": "not_found_error", "message": "mock"}})
        answers = rules[index]["answers"]
        position = used[index]
        if purpose == "research":
            position = data["clarification"]["number"] if data["clarification"] else 0
        entry = answers[min(position, len(answers) - 1)]
        used[index] += 1
        await asyncio.sleep(entry.get("delay", 0))
        if "answer" not in entry:
            return httpx.Response(entry["status"], json=entry["body"])
        text = json.dumps(entry["answer"], ensure_ascii=False)
        tokens = len(request.content) // 4, len(text) // 4
        if anthropic:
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
    parser = argparse.ArgumentParser(description="Обработчик планирования QA Studio", allow_abbrev=False)
    parser.add_argument("--mock-answers", type=Path, help="файл подменённых ответов модели для режима mock")
    args = parser.parse_args()
    dsn = os.environ.pop("DATABASE_URL", "")
    if not dsn:
        parser.error("не задана переменная DATABASE_URL")
    try:
        repositories = reader.Repositories.from_environment()
        source = reader.source_from_environment()
        publishing = publisher.settings()
        remote = github.from_environment()
    except (ChangesError, ValueError) as exc:
        parser.error(str(exc))
    transport = mock_transport(load_mock(args.mock_answers)) if args.mock_answers else None
    context = Context(dsn, repositories, source, transport, publishing, remote)

    async def run():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(number, stop.set)
        await serve(context, stop)

    try:
        asyncio.run(run())
    except psycopg.Error as error:
        print(f"Ошибка PostgreSQL ({error.sqlstate or 'нет соединения'})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
