import asyncio
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import httpx
import pytest
from psycopg.conninfo import make_conninfo

from access.tests import test_registry as registry
from apps.qa.changes.reader import CHAT, TESTS, Repositories
from apps.qa.changes.rules import RULES_SHA
from apps.qa.changes.tests.test_reader import catalog, commit_files, git, init, scenario
from apps.qa.runner import protocol
from app import generator, model_calls, planner, providers
from conftest import ROOT, add_scenario

COVERAGE = {
    "format": 1, "repository": "vibe-chat-app", "areas": [
        {"id": "shared", "title": "Общее состояние", "effect": "permanent", "paths": ["app/store.ts"]},
        {"id": "routing", "title": "Маршрутизация", "effect": "permanent", "paths": ["api/routing.py"]},
        {"id": "models", "title": "Модели", "effect": "scenarios", "paths": ["app/models/*"],
         "scenarios": ["model-catalog", "model-reload", "model-session-boundary", "chat-reply"]},
        {"id": "docs", "title": "Документация", "effect": "scenarios", "scenarios": [], "paths": ["README.md"]},
    ],
}
PERMANENT = ("auth-session", "conversation-isolation", "model-catalog", "model-session-boundary")
RELOAD_TITLE = "Выбранная модель после обновления вкладки"
SESSION_TITLE = "Выбор модели при смене пользователя"
CRITERION = {
    "id": "c1", "source": "answer", "requirement": "После обновления вкладки выбранная модель сохраняется.",
    "precondition": "Выполнен вход.", "action": "Выбрать модель и обновить вкладку.",
    "expected": "До и после обновления выбрана Модель 2.", "scope": "Та же вкладка.",
}
QUESTION = {
    "kind": "question", "question": "После какого действия проверять выбранную модель?",
    "options": ["После обновления той же вкладки", "После выхода и входа другого пользователя"],
    "scenario_id": None, "criteria": [], "data": [], "additions": [],
}
UNSUPPORTED = {
    "kind": "unsupported", "question": "QA Studio не оценивает качество ответов чата.",
    "options": ["Чат отвечает на одно сообщение."], "scenario_id": None, "criteria": [], "data": [], "additions": [],
}


def plan(scenario_id="model-reload", additions=(), **changes):
    answer = {
        "kind": "plan", "question": None, "options": [], "scenario_id": scenario_id, "criteria": [CRITERION],
        "data": [{"name": "model", "value": "Модель 2"}], "additions": list(additions),
    } | changes
    return answer | {"criteria": [{"author_data": []} | item for item in answer["criteria"]]}


def public(answer):
    return [{key: value for key, value in item.items() if key != "author_data"} for item in answer["criteria"]]


@pytest.fixture(scope="module")
def repos(tmp_path_factory):
    base = tmp_path_factory.mktemp("planning").resolve()
    source = init(base / "source")
    shas = {"root": commit_files(source, {"README.md": b"chat\n"}, "root")}
    shas["base"] = commit_files(source, {"README.md": b"chat 1\n"}, "base")
    shas["models"] = commit_files(source, {"app/models/list.ts": b"export const list = []\n"}, "models")
    shas["store"] = commit_files(source, {"app/store.ts": b"export {}\n"}, "store")
    shas["docs"] = commit_files(source, {"README.md": b"chat 2\n"}, "docs")
    shas["routing"] = commit_files(source, {"api/routing.py": b"route = 1\n"}, "routing")
    copy = init(base / CHAT)
    git(copy, "fetch", "-q", "--no-write-fetch-head", str(source), shas["root"])
    tests = init(base / TESTS)
    present = {f"tests/{name}.users.ts": b"test\n" for name in PERMANENT}
    rules = dict(required=True, permanent=True, trigger="rules", users=1, areas=[])
    shas["catalog"] = commit_files(tests, {
        "specs/scenarios.json": catalog(
            scenario("auth-session", "tests/auth-session.users.ts", **rules),
            scenario("conversation-isolation", "tests/conversation-isolation.users.ts", **rules),
            scenario("model-catalog", "tests/model-catalog.users.ts", **rules | {"areas": ["models"]}),
            scenario("model-reload", None, required=False, permanent=False, trigger="task", areas=["models"],
                     title=RELOAD_TITLE),
            scenario("model-session-boundary", "tests/model-session-boundary.users.ts",
                     **rules | {"areas": ["models"], "title": SESSION_TITLE}),
            scenario("chat-reply", None, required=False, permanent=False, trigger="separate_task", areas=["models"]),
        ),
        "coverage-map.json": json.dumps(COVERAGE, ensure_ascii=False).encode(),
        "specs/product.md": "# Описание чата\n".encode(),
        "tests/smoke.spec.ts": b"test\n",
    } | present, "Каталог")
    return {"source": source, "copy": copy, "tests": tests, **shas}


def register(db, repos, commit, base, environment="prod"):
    registry.register("registry_admin", environment, f"https://{environment}.test", repos[commit] if commit in repos
                      else commit, repos.get(base, base))
    version = db.execute("SELECT max(version_no) FROM environments.versions WHERE environment = %s",
                         (environment,)).fetchone()[0]
    db.execute("""
        UPDATE qa.measurements SET version_no = %s, commit_sha = %s, instance = 'process-9', checked_at = clock_timestamp()
        WHERE environment = %s
    """, (version, repos.get(commit, commit), environment))
    return version


@pytest.fixture
def stand(db, repos):
    version = register(db, repos, "models", "base")
    db.execute("INSERT INTO qa.catalog (catalog_sha, scenario_ids) VALUES (%s, %s)", (repos["catalog"], [
        "auth-session", "conversation-isolation", "model-catalog", "model-reload", "model-session-boundary", "chat-reply",
    ]))
    yield {"version": version}
    db.execute("DELETE FROM qa.catalog")


def dsn(role="qa_runner"):
    return make_conninfo(host="127.0.0.1", port=registry.STAND["port"], dbname="vibe", user=role,
                         password=registry.PASSWORDS[role])


def context(repos, rules, source=True, transport=None):
    repositories = Repositories({CHAT: str(repos["copy"]), TESTS: str(repos["tests"])})
    if transport is None and rules is not None:
        transport = planner.mock_transport(rules)
    return planner.Context(dsn(), repositories, repos["source"] if source else None, transport)


def recording(rules):
    inner, seen = planner.mock_transport(rules), []

    async def handle(request):
        body = json.loads(request.content)
        anthropic = "messages" in body
        content = body["messages"][0]["content"] if anthropic else body["input"]
        seen.append(json.loads(content) | {"raw": request.content.decode(),
                                           "instructions": body["system" if anthropic else "instructions"]})
        return await inner.handler(request)

    return httpx.MockTransport(handle), seen


@contextmanager
def planning(repos, rules, source=True, transport=None):
    box, ready, failure = {}, threading.Event(), []

    def run():
        async def main():
            box["stop"], box["loop"] = asyncio.Event(), asyncio.get_running_loop()
            ready.set()
            await planner.serve(context(repos, rules, source, transport), box["stop"])
        try:
            asyncio.run(main())
        except BaseException as error:
            failure.append(error)
            ready.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(5)
    try:
        yield
    finally:
        if thread.is_alive():
            box["loop"].call_soon_threadsafe(box["stop"].set)
        thread.join(20)
        assert not thread.is_alive()
        if failure:
            raise failure[0]


def wait_for(read, condition, limit=20):
    deadline = time.monotonic() + limit
    while True:
        value = read()
        if condition(value):
            return value
        assert time.monotonic() < deadline, value
        time.sleep(0.1)


def create(user, text, version, environment="prod", key=None):
    return user.request("POST", "/api/tasks", {
        "kind": "text", "text": text, "environment": environment, "version_no": version,
        "idempotency_key": key or secrets.token_hex(8),
    }, status=201)


def decide(user, task, action, status=200, error=None, key=None, **fields):
    body = {"action": action, "expected_version": task["version"], "idempotency_key": key or secrets.token_hex(8)}
    return user.request("POST", f"/api/tasks/{task['id']}/decisions", body | fields, status=status, error=error)


def task_of(user, task_id):
    return lambda: user.request("GET", f"/api/tasks/{task_id}")


def settled(task):
    return task["status"] not in ("planning",)


def events(db, task_id):
    return db.execute("SELECT type, status FROM qa.events WHERE task_id = %s ORDER BY seq", (task_id,)).fetchall()


def calls(db, task_id):
    return db.execute("SELECT state, reason FROM qa.model_calls WHERE task_id = %s ORDER BY id", (task_id,)).fetchall()


def test_question_answer_plan_and_approval(user, clients, db, repos, stand):
    rules = [
        {"match": "той же вкладки", "answers": [{"answer": plan()}]},
        {"match": "сохранение модели", "answers": [{"answer": QUESTION}]},
        {"match": "Изолир", "answers": [{"answer": plan(None)}]},
    ]
    first = create(user, "Проверь сохранение модели", stand["version"])
    assert first["status"] == "planning" and first["step"] == "plan" and first["mode"] == "mock"
    with planning(repos, rules):
        waiting = wait_for(task_of(user, first["id"]), settled)
        assert waiting["status"] == "needs_input" and waiting["plan_version"] is None and waiting["step"] is None
        assert waiting["question"].startswith(QUESTION["question"])
        assert all(option in waiting["question"] for option in QUESTION["options"])
        second = create(user, "Изолировать диалоги", stand["version"])
        done = wait_for(task_of(user, second["id"]), settled)
        assert done["status"] == "awaiting_approval"
        assert user.request("GET", f"/api/tasks/{first['id']}")["status"] == "needs_input"
    with planning(repos, rules):
        time.sleep(1)
        assert user.request("GET", f"/api/tasks/{first['id']}")["version"] == waiting["version"]
        other = clients().login()
        decide(other, waiting, "answer", 403, "forbidden_not_owner", text="Чужой ответ")
        replies = [decide(user, waiting, "answer", key="answer-first", text="После обновления той же вкладки.")
                   for _ in range(2)]
        assert replies[0] == replies[1] and replies[0]["status"] == "planning"
        assert [item["text"] for item in replies[0]["history"]] == ["После обновления той же вкладки."]
        decide(user, waiting, "answer", 409, "version_mismatch", text="Ещё ответ")
        ready = wait_for(task_of(user, first["id"]), settled)
    assert ready["status"] == "awaiting_approval" and ready["plan_version"] == 1 and len(ready["history"]) == 1
    plans = user.request("GET", f"/api/tasks/{first['id']}/plans")
    assert len(plans) == 1
    current = plans[0]
    assert current["status"] == "proposed" and current["test_sha"] == repos["catalog"] and current["rules_sha"] == RULES_SHA
    assert current["diff_known"] is True and current["target"]["commit_sha"] == repos["models"]
    assert current["criteria"] == [CRITERION] and current["data"] == {"model": "Модель 2"}
    checks = {item["scenario_id"]: item for item in current["checks"]}
    assert {key for key, item in checks.items() if item["selection"] == "required"} == {
        "smoke", "model-reload", "model-catalog", "model-session-boundary",
    }
    assert checks["model-reload"]["has_test"] is False and checks["model-reload"]["reason"] == "Сценарий задачи."
    assert checks["chat-reply"]["selection"] == "excluded" and checks["auth-session"]["selection"] == "excluded"
    assert current["blocks_if_missing"] == ["smoke", "model-catalog", "model-reload", "model-session-boundary"]
    assert current["answer_quality_caveat"] is None
    approved = decide(user, ready, "approve", key="approve-1", plan_version=1)
    assert approved["status"] == "generating" and approved["step"] == "research" and approved["first_run_id"] is None
    assert decide(user, ready, "approve", key="approve-1", plan_version=1) == approved
    plan_row = user.request("GET", f"/api/tasks/{first['id']}/plans")[0]
    assert plan_row["status"] == "approved" and plan_row["approved_at"]
    assert plan_row["approved_by"] == {"id": user.me["id"], "display_name": user.me["display_name"]}
    assert calls(db, first["id"]) == [("ok", None), ("ok", None)]
    assert db.execute("SELECT count(*) FROM qa.runs WHERE task_id = %s", (first["id"],)).fetchone()[0] == 0
    assert events(db, first["id"]) == [
        ("task_created", "planning"), ("task_changed", "needs_input"), ("task_changed", "planning"),
        ("plan_changed", "proposed"), ("task_changed", "awaiting_approval"), ("plan_changed", "approved"),
        ("task_changed", "generating"),
    ]
    outside = user.request("GET", f"/api/tasks/{second['id']}/plans")[0]
    assert outside["checks"][1] == {"scenario_id": second["id"], "selection": "required",
                                    "reason": "Новый тест задачи: сценария в каталоге нет.", "has_test": False}
    assert outside["blocks_if_missing"][:2] == ["smoke", second["id"]]


def test_planner_receives_runner_operations():
    changes = {"history": None, "target": {"environment": "stage"}, "diff_known": False, "diff_reason": None,
               "paths": [], "catalog": {"scenarios": []}, "product": ""}
    data = planner.request_data(SimpleNamespace(text="Задача", history=[]), changes, [], set(), {})
    assert data["operations"] == list(generator.OPERATIONS)
    assert all(any(item.startswith(f"{action}:") for item in data["operations"]) for action in protocol.ACTIONS)


def test_agents_plan_without_operations(user, db, repos, stand, monkeypatch):
    monkeypatch.setattr(planner.checks, "TEST_AUTHOR", "agents")
    text = "Проверь, что в поле сообщения чата помещается 4500 символов"
    criterion = CRITERION | {"requirement": "Поле сообщения вмещает 4500 символов.", "author_data": ["length", "label"]}
    answer = plan(None, criteria=[criterion], data=[{"name": "length", "value": "4500"}])
    transport, seen = recording([{"match": "4500", "answers": [{"answer": answer}]}])
    with planning(repos, None, transport=transport):
        task = wait_for(task_of(user, create(user, text, stand["version"])["id"]), settled)
    assert (task["status"], task["question"]) == ("awaiting_approval", None)
    assert user.request("GET", f"/api/tasks/{task['id']}/plans")[0]["data"] == {"length": "4500"}
    assert "operations" not in seen[0]
    instructions = providers.payload(providers.PRIMARY, planner.AGENT_PROMPT, {}, planner.SCHEMA, 1, None)["system"]
    assert seen[0]["instructions"] == instructions and "operations" not in planner.AGENT_PROMPT
    assert "нельзя выполнить в браузере" in planner.AGENT_PROMPT and "%(" not in planner.AGENT_PROMPT + planner.PROMPT


def test_unsupported_revision_and_competing_decisions(user, clients, db, repos, stand):
    rules = [
        {"match": "убери smoke", "answers": [{"answer": plan()}]},
        {"match": "отвечает на вопросы", "answers": [{"answer": UNSUPPORTED}]},
        {"match": "Модель 2", "answers": [{"answer": plan()}]},
    ]
    text = "Проверь, что чат правильно отвечает на вопросы"
    with planning(repos, rules):
        refused = create(user, text, stand["version"])
        refused = wait_for(task_of(user, refused["id"]), settled)
        assert refused["status"] == "needs_input" and refused["text"] == text
        assert refused["question"] == (
            f"{UNSUPPORTED['question']}\n\nБлизкие проверки, которые можно выполнить:\n- {UNSUPPORTED['options'][0]}"
        )
        assert planner.compose("unsupported", UNSUPPORTED["question"], []) == UNSUPPORTED["question"]
        assert user.request("GET", f"/api/tasks/{refused['id']}/plans") == []
        contested = create(user, "Модель 2 после обновления вкладки при одновременных решениях", stand["version"])
        task = create(user, "Выбрать Модель 2 и обновить вкладку", stand["version"])
        contested = wait_for(task_of(user, contested["id"]), settled)
        first = wait_for(task_of(user, task["id"]), settled)
        barrier = Barrier(2)

        def compete(action):
            barrier.wait(timeout=5)
            fields = {"plan_version": 1} | ({"text": "Проверить ещё раз"} if action == "revise" else {})
            body = {"action": action, "expected_version": contested["version"], "idempotency_key": secrets.token_hex(8)}
            with user.connect("POST", f"/api/tasks/{contested['id']}/decisions", body | fields) as response:
                return response.status, json.loads(response.read())

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(compete, ["approve", "revise"]))
        assert sorted(status for status, _ in results) == [200, 409]
        assert next(body for status, body in results if status == 409)["code"] == "version_mismatch"
        assert len(user.request("GET", f"/api/tasks/{contested['id']}")["history"]) == (
            1 if next(body for status, body in results if status == 200)["status"] == "planning" else 0)
        other = clients().login()
        decide(other, first, "approve", 403, "forbidden_not_owner", plan_version=1)
        decide(user, first, "approve", 409, "version_mismatch", plan_version=2)
        decide(user, first | {"version": first["version"] - 1}, "approve", 409, "version_mismatch", plan_version=1)
        decide(user, first, "revise", plan_version=1, text="Проверить ещё и убери smoke")
        revised = wait_for(task_of(user, task["id"]), settled)
    assert revised["status"] == "awaiting_approval" and revised["plan_version"] == 2
    assert [item["action"] for item in revised["history"]] == ["revise"]
    plans = user.request("GET", f"/api/tasks/{task['id']}/plans")
    assert [item["status"] for item in plans] == ["superseded", "proposed"]
    assert "smoke" in plans[1]["blocks_if_missing"]
    assert {item["scenario_id"] for item in plans[1]["checks"] if item["selection"] == "required"} >= {"smoke", "model-reload"}
    decide(user, revised, "approve", 409, "version_mismatch", plan_version=1)
    assert decide(user, revised, "approve", plan_version=2)["status"] == "generating"
    assert [item["status"] for item in user.request("GET", f"/api/tasks/{task['id']}/plans")] == ["superseded", "approved"]


def test_chat_reply_plan(user, db, repos, stand):
    docs = register(db, repos, "docs", "store")
    criterion = CRITERION | {"source": "text", "requirement": "Чат отвечает на сообщение «Привет»."}
    answer = plan(scenario_id="chat-reply", criteria=[criterion], data=[{"name": "message", "value": "Привет"}])
    with planning(repos, [{"match": "Привет", "answers": [{"answer": answer}]}]):
        task = create(user, "Проверь, что чат отвечает на сообщение «Привет»", docs)
        assert wait_for(task_of(user, task["id"]), settled)["status"] == "awaiting_approval"
    saved = user.request("GET", f"/api/tasks/{task['id']}/plans")[0]
    checks = {item["scenario_id"]: item for item in saved["checks"]}
    assert saved["data"] == {"message": "Привет"} and "chat-reply" in saved["blocks_if_missing"]
    assert (checks["chat-reply"]["selection"], checks["chat-reply"]["reason"]) == ("required", "Сценарий задачи.")


def test_additions_and_invalid_answers(user, db, repos, stand):
    docs = register(db, repos, "docs", "store")
    bad = {"scenario_id": "chat-reply", "reason": "Ответ тоже"}
    rules = [
        {"match": "добавь", "answers": [{"answer": plan(additions=[bad])},
                                        {"answer": plan(additions=[{"scenario_id": "auth-session", "reason": "Сеанс"}])}]},
        {"match": "обязательный", "answers": [{"answer": plan(additions=[{"scenario_id": "smoke", "reason": "x"}])}]},
        {"match": "дважды", "answers": [{"answer": plan(scenario_id="chat-reply",
                                                        criteria=[CRITERION, CRITERION | {"id": "c2"}])}]},
    ]
    with planning(repos, rules):
        accepted = create(user, "добавь сеанс после обновления вкладки", docs)
        rejected = create(user, "обязательный повтор", docs)
        separate = create(user, "дважды неверно", docs)
        accepted, rejected, separate = (wait_for(task_of(user, item["id"]), settled) for item in (accepted, rejected, separate))
    assert accepted["status"] == "awaiting_approval"
    assert calls(db, accepted["id"]) == [("failed", "addition_rejected"), ("ok", None)]
    checks = {item["scenario_id"]: item for item in user.request("GET", f"/api/tasks/{accepted['id']}/plans")[0]["checks"]}
    assert checks["auth-session"] == {"scenario_id": "auth-session", "selection": "required",
                                      "reason": "Добавлено моделью: Сеанс", "has_test": True}
    assert checks["chat-reply"]["selection"] == "excluded" and checks["conversation-isolation"]["selection"] == "excluded"
    for task, reason in ((rejected, "addition_rejected"), (separate, "invalid_response")):
        assert task["status"] == "failed" and task["reason"] == "invalid_response" and task["step"] == "plan"
        assert calls(db, task["id"]) == [("failed", reason), ("failed", reason)]
        assert user.request("GET", f"/api/tasks/{task['id']}/plans") == []
    retried = decide(user, separate, "retry")
    assert retried["status"] == "planning" and retried["reason"] is None


def test_commit_fetch_missing_and_unknown_diff(user, db, repos, stand):
    rules = [{"match": "модель", "answers": [{"answer": plan()}]}]
    routing = register(db, repos, "routing", "docs")
    missing = register(db, repos, "e" * 40, "models", "stage")
    with planning(repos, rules, source=False):
        lost = create(user, "модель на stage", missing, "stage")
        lost = wait_for(task_of(user, lost["id"]), settled)
        local = create(user, "модель без источника после обновления вкладки", routing)
        local = wait_for(task_of(user, local["id"]), settled)
    assert lost["status"] == "failed" and lost["reason"] == "commit_missing" and calls(db, lost["id"]) == []
    assert local["reason"] == "commit_missing"
    assert user.request("GET", f"/api/tasks/{lost['id']}/plans") == []
    with planning(repos, rules):
        assert decide(user, local, "retry")["status"] == "planning"
        local = wait_for(task_of(user, local["id"]), settled)
        unknown = register(db, repos, "store", "f" * 40)
        guess = create(user, "модель при неизвестной базе после обновления вкладки", unknown)
        guess = wait_for(task_of(user, guess["id"]), settled)
    assert git(repos["copy"], "cat-file", "-t", repos["routing"]) == "commit"
    assert git(repos["copy"], "for-each-ref") == "" and not (repos["copy"] / ".git" / "FETCH_HEAD").exists()
    full = user.request("GET", f"/api/tasks/{local['id']}/plans")[0]
    assert full["diff_known"] is True
    assert full["answer_quality_caveat"] == "Качество ответов не проверялось: изменения в области «Маршрутизация»."
    assert {item["scenario_id"] for item in full["checks"] if item["selection"] == "required"} >= set(PERMANENT)
    blind = user.request("GET", f"/api/tasks/{guess['id']}/plans")[0]
    assert blind["diff_known"] is False and blind["target"]["base_sha"] == "f" * 40
    assert blind["answer_quality_caveat"] == "Качество ответов не проверялось: изменения маршрутизации и провайдеров не исключены."
    reasons = {item["scenario_id"]: item["reason"] for item in blind["checks"]}
    assert all("diff неизвестен, базового commit нет в локальной копии" in reasons[name] for name in PERMANENT)


def test_access_loss_in_both_waiting_states(user, clients, db, repos, stand):
    rules = [{"match": "вопрос", "answers": [{"answer": QUESTION}]}, {"match": "план", "answers": [{"answer": plan()}]}]
    with planning(repos, rules):
        asking = create(user, "вопрос", stand["version"])
        approving = create(user, "план после обновления вкладки", stand["version"])
        for task in (asking, approving):
            wait_for(task_of(user, task["id"]), settled)
        before = db.execute("SELECT count(*) FROM qa.model_calls").fetchone()[0]
        for action in ("suspend", "resume"):
            assert registry.set_state(user.credentials["login"], action) == "ok"
        observer = clients().login()
        for task in (asking, approving):
            cancelled = wait_for(task_of(observer, task["id"]), lambda item: item["status"] == "cancelled", 10)
            assert cancelled["cancel"] == {"actor": None, "at": cancelled["cancel"]["at"], "reason": "access_suspended"}
            assert [kind for kind, _ in events(db, task["id"])].count("cancel_requested") == 1
        time.sleep(1)
    assert db.execute("SELECT count(*) FROM qa.model_calls").fetchone()[0] == before
    assert [item["status"] for item in observer.request("GET", f"/api/tasks/{approving['id']}/plans")] == ["superseded"]


def test_paid_stop_quota_registry_and_target_change(user, db, repos, stand):
    rules = [{"match": "вопрос", "answers": [{"answer": QUESTION}]}, {"match": "ответ", "answers": [{"answer": plan()}]}]
    db.execute("UPDATE access.settings SET paid_allowed = false")
    try:
        user.request("POST", "/api/tasks", {
            "kind": "text", "text": "вопрос", "environment": "prod", "version_no": stand["version"],
            "idempotency_key": secrets.token_hex(8),
        }, status=503, error="paid_operations_stopped")
    finally:
        db.execute("UPDATE access.settings SET paid_allowed = true")
    task = create(user, "вопрос", stand["version"])
    db.execute("UPDATE access.settings SET paid_allowed = false")
    with planning(repos, rules):
        stopped = wait_for(task_of(user, task["id"]), settled)
        assert stopped["status"] == "failed" and stopped["reason"] == "paid_operations_stopped"
        db.execute("UPDATE access.settings SET paid_allowed = true")
        decide(user, stopped, "retry")
        waiting = wait_for(task_of(user, task["id"]), settled)
    changed = register(db, repos, "store", "models")
    decide(user, waiting, "answer", text="ответ: после обновления вкладки")
    with db.transaction():
        db.execute("LOCK TABLE access.accounts IN ACCESS EXCLUSIVE MODE")
        with planning(repos, rules):
            time.sleep(4)
            assert db.execute("SELECT status FROM qa.tasks WHERE id = %s", (task["id"],)).fetchone() == ("planning",)
            assert calls(db, task["id"]) == [("ok", None)]
    with planning(repos, rules):
        ready = wait_for(task_of(user, task["id"]), settled)
    assert ready["status"] == "awaiting_approval" and ready["target"]["version_no"] == changed
    assert user.request("GET", f"/api/tasks/{task['id']}/plans")[0]["target"]["commit_sha"] == repos["store"]
    assert ("task_changed", "planning") in events(db, task["id"])[-4:]
    for _ in range(20):
        create(user, "вопрос", changed)


def run_planner(repos, rules, scratch):
    answers = scratch / "answers.json"
    answers.write_text(json.dumps({"rules": rules}, ensure_ascii=False))
    env = {
        "PATH": os.environ["PATH"], "DATABASE_URL": dsn(), "PYTHONPATH": f"{ROOT}:{ROOT / 'apps/qa/api'}",
        "VIBE_CHAT_APP_DIR": str(repos["copy"]), "VIBE_CHAT_E2E_DIR": str(repos["tests"]),
        "QA_CHAT_SOURCE": str(repos["source"]),
    }
    return subprocess.Popen([sys.executable, "-B", "-m", "app.planner", "--mock-answers", str(answers)],
                            cwd=ROOT / "apps/qa/api", env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def stop(process, sig=signal.SIGTERM):
    process.send_signal(sig)
    output = process.communicate(timeout=20)[0].decode()
    assert process.returncode == (0 if sig == signal.SIGTERM else -sig), output
    return output


def test_process_restart_crash_and_unknown_outcome(user, clients, db, repos, stand, tmp_path):
    rules = [
        {"match": "долго", "answers": [{"answer": plan(), "delay": 30}]},
        {"match": "той же вкладки", "answers": [{"answer": plan()}]},
        {"match": "сохранение", "answers": [{"answer": QUESTION}]},
    ]
    waiting = create(user, "Проверь сохранение модели", stand["version"])
    process = run_planner(repos, rules, tmp_path)
    try:
        waiting = wait_for(task_of(user, waiting["id"]), settled)
        second = run_planner(repos, rules, tmp_path)
        assert "уже работает" in second.communicate(timeout=20)[0].decode() and second.returncode == 1
        stop(process)
        process = run_planner(repos, rules, tmp_path)
        decide(user, waiting, "answer", key="restart-answer", text="После обновления той же вкладки.")
        decide(user, waiting, "answer", key="restart-answer", text="После обновления той же вкладки.")
        assert wait_for(task_of(user, waiting["id"]), settled)["status"] == "awaiting_approval"
        slow = create(user, "долго думать", stand["version"])
        wait_for(lambda: calls(db, slow["id"]), lambda rows: rows == [("sent", None)])
        stop(process, signal.SIGKILL)
        process = run_planner(repos, rules, tmp_path)
        failed = wait_for(task_of(user, slow["id"]), settled)
    finally:
        if process.poll() is None:
            stop(process)
    assert failed["status"] == "failed" and failed["reason"] == "outcome_unknown"
    assert calls(db, slow["id"]) == [("unknown", "outcome_unknown")]
    assert calls(db, waiting["id"]) == [("ok", None), ("ok", None)]
    assert len(user.request("GET", f"/api/tasks/{waiting['id']}")["history"]) == 1
    assert len(user.request("GET", f"/api/tasks/{waiting['id']}/plans")) == 1
    decide(user, failed, "retry", 409, "outcome_unknown")
    path = f"/api/tasks/{slow['id']}/decisions"
    body = {"action": "reconcile", "expected_version": failed["version"], "idempotency_key": "reconcile-early"}
    with user.connect("POST", path, body) as early:
        assert (early.status, json.loads(early.read())["code"]) == (409, "call_in_progress")
        assert 0 < int(early.headers["Retry-After"]) <= 180
    decide(user, failed, "retry", 409, "outcome_unknown")
    db.execute("SET session_replication_role = replica")
    age = "UPDATE qa.model_calls SET created_at = clock_timestamp() - make_interval(secs => %s) WHERE task_id = %s"
    db.execute(age, (165, slow["id"]))
    decide(user, failed, "reconcile", 409, "call_in_progress")
    db.execute(age, (181, slow["id"]))
    db.execute("RESET session_replication_role")
    decide(clients().login(), failed, "reconcile", 403, "forbidden_not_owner")
    decide(user, failed, "retry", 409, "outcome_unknown")
    checked = user.request("POST", path, body)
    assert (checked["status"], checked["reason"]) == ("failed", "outcome_reconciled")
    assert user.request("POST", path, body) == checked
    decide(user, checked, "reconcile", 409, "decision_not_allowed")
    assert db.execute("""
        SELECT state, reconciled_at IS NOT NULL, input_tokens, output_tokens FROM qa.model_calls WHERE task_id = %s
    """, (slow["id"],)).fetchall() == [("unknown", True, None, None)]
    assert decide(user, checked, "retry")["status"] == "planning"


def test_internal_error_during_call_allows_reconciliation(user, db, repos, stand, monkeypatch):
    def broken(*_):
        raise RuntimeError("сбой")

    monkeypatch.setattr(providers, "parse", broken)
    with planning(repos, [{"match": "Однозначный", "answers": [{"answer": plan()}]}]):
        task = create(user, "Однозначный план", stand["version"])
        failed = wait_for(task_of(user, task["id"]), lambda item: item["reason"] == "outcome_unknown")
    assert failed["status"] == "failed" and calls(db, task["id"]) == [("unknown", "outcome_unknown")]
    assert [row[0] for row in db.execute("""
        SELECT detail FROM qa.events WHERE task_id = %s AND status = 'failed' ORDER BY seq
    """, (task["id"],))] == ["internal_error", "outcome_unknown"]
    decide(user, failed, "retry", 409, "outcome_unknown")
    decide(user, failed, "reconcile", 409, "call_in_progress")


def test_cancel_and_suspension_during_call(user, db, repos, stand):
    rules = [{"match": "отмена", "answers": [{"answer": plan(), "delay": 4}]},
             {"match": "пауза", "answers": [{"answer": plan(), "delay": 4}]}]
    with planning(repos, rules):
        cancelled = create(user, "отмена во время ответа", stand["version"])
        wait_for(lambda: calls(db, cancelled["id"]), lambda rows: rows == [("sent", None)])
        current = user.request("GET", f"/api/tasks/{cancelled['id']}")
        assert decide(user, current, "cancel")["cancel"]["reason"] == "user_cancelled"
        wait_for(lambda: calls(db, cancelled["id"]), lambda rows: rows and rows[0][0] != "sent")
        paused = create(user, "пауза во время ответа", stand["version"])
        wait_for(lambda: calls(db, paused["id"]), lambda rows: rows == [("sent", None)])
        for action in ("suspend", "resume"):
            assert registry.set_state(user.credentials["login"], action) == "ok"
        wait_for(lambda: calls(db, paused["id"]), lambda rows: rows and rows[0][0] != "sent")
        time.sleep(6)
    for task, reason in ((cancelled, "user_cancelled"), (paused, "access_suspended")):
        assert calls(db, task["id"]) == [("unknown", "outcome_unknown")]
        status, cancel = db.execute("""
            SELECT t.status, c.reason FROM qa.tasks t JOIN qa.cancellations c ON c.task_id = t.id WHERE t.id = %s
        """, (task["id"],)).fetchone()
        assert (status, cancel) == ("cancelled", reason)
        assert events(db, task["id"])[-2:] == [("cancel_requested", "planning"), ("task_changed", "cancelled")]
        assert db.execute("SELECT count(*) FROM qa.plans WHERE task_id = %s", (task["id"],)).fetchone() == (0,)


def test_stale_lease_discards_result(user, db, repos, stand):
    rules = [{"match": "медленно", "answers": [{"answer": plan(), "delay": 3}]}]
    with planning(repos, rules):
        task = create(user, "медленно", stand["version"])
        wait_for(lambda: calls(db, task["id"]), lambda rows: rows == [("sent", None)])
        db.execute("UPDATE qa.tasks SET lease_no = lease_no + 1000, lease_until = clock_timestamp() + interval '4 seconds'"
                   " WHERE id = %s", (task["id"],))
        wait_for(lambda: calls(db, task["id"]), lambda rows: rows == [("ok", None)])
        assert db.execute("SELECT status, version FROM qa.tasks WHERE id = %s", (task["id"],)).fetchone() == (
            "planning", task["version"])
        failed = wait_for(task_of(user, task["id"]), settled)
    assert failed["status"] == "failed" and failed["reason"] == "result_not_saved"
    assert calls(db, task["id"]) == [("ok", None)]
    assert user.request("GET", f"/api/tasks/{task['id']}/plans") == []


def test_overview_coverage_examples_and_saved_plan(user, db, repos, stand):
    overview = user.request("GET", "/api/overview")
    assert overview["examples"][0] == {"text": "Проверь сохранение модели", "environment": "prod"}
    assert overview["coverage"] == {"catalog_sha": repos["catalog"], "verified": 0, "total": 6}
    add_scenario(db, "model-catalog")
    db.execute("UPDATE qa.saved_scenarios SET test_sha = %s WHERE scenario_id = 'model-catalog'", (repos["catalog"],))
    assert user.request("GET", "/api/overview")["coverage"]["verified"] == 1
    db.execute("UPDATE qa.catalog SET catalog_sha = %s", ("9" * 40,))
    assert user.request("GET", "/api/overview")["coverage"] == {"catalog_sha": "9" * 40, "verified": 0, "total": 6}
    db.execute("DELETE FROM qa.catalog")
    assert user.request("GET", "/api/overview")["coverage"] is None
    task = user.create()
    assert user.request("GET", f"/api/tasks/{task['id']}/plans")[0]["blocks_if_missing"] == ["smoke"]


def test_migration_from_research_with_data(postgres):
    container = registry.STAND["id"]
    database = "upgrade_" + secrets.token_hex(4)
    with registry.connect("postgres") as admin:
        admin.execute(f"CREATE DATABASE {database}")
    try:
        def psql(*args):
            return registry.docker("exec", container, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", "postgres",
                                   "-d", database, *args)

        psql("-c", "CREATE SCHEMA qa AUTHORIZATION qa_owner; CREATE SCHEMA access; CREATE SCHEMA environments;"
                   "CREATE TABLE qa.migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());"
                   "ALTER TABLE qa.migrations OWNER TO qa_owner")
        for name in ("0001_qa", "0002_queue", "0003_results", "0004_model_calls", "0005_research"):
            psql("-c", "SET ROLE qa_owner", "-f", f"/qa/{name}.sql",
                 "-c", f"INSERT INTO qa.migrations (name) VALUES ('{name}')")
        checks = [{"scenario_id": "smoke", "selection": "required", "reason": "x", "has_test": True},
                  {"scenario_id": "login", "selection": "required", "reason": "y", "has_test": True},
                  {"scenario_id": "chat-reply", "selection": "excluded", "reason": "z", "has_test": False}]
        psql("-c", f"""
            INSERT INTO qa.profiles VALUES ('prt_1', gen_random_uuid(), 'Участник');
            INSERT INTO qa.tasks (id, author_id, author_name, suspension_seq, kind, scenario_id, target, mode, status,
                                  plan_version, test_id, first_run_id)
            VALUES ('tsk_1', 'prt_1', 'Участник', 0, 'saved', 'login', '{{}}', 'none', 'ready', 1, 'tst_1', 'run_1');
            INSERT INTO qa.plans (task_id, version, status, target, test_sha, rules_sha, diff_known, criteria, checks, data)
            VALUES ('tsk_1', 1, 'approved', '{{}}', '{"c" * 40}', '{"c" * 40}', false, '[{{}}]', '{json.dumps(checks)}', '{{}}');
            INSERT INTO qa.tests (id, task_id, plan_version, scenario_id, status, path, file_sha256, assertions)
            VALUES ('tst_1', 'tsk_1', 1, 'login', 'verified', 'tests/login.users.ts', '{"d" * 64}', '[]');
            INSERT INTO qa.runs (id, task_id, test_id, plan_version, initiator_id, initiator_name, suspension_seq,
                                 target, test_sha, file_sha256)
            VALUES ('run_1', 'tsk_1', 'tst_1', 1, 'prt_1', 'Участник', 0, '{{}}', '{"c" * 40}', '{"d" * 64}');
        """)
        for _ in range(2):
            psql("-c", "SET ROLE qa_owner", "-f", "/qa/migrate.sql")
        rows = psql("-A", "-t", "-c", "SELECT blocks_if_missing, answer_quality_caveat IS NULL FROM qa.plans; "
                                      "SELECT name FROM qa.migrations ORDER BY name DESC LIMIT 1; "
                                      "SELECT count(*) FROM qa.runs; "
                                      "SELECT status, observations, content IS NULL, structure_ok IS NULL FROM qa.tests; "
                                      "SELECT count(*) FROM qa.verifications; "
                                      "SELECT count(*) FROM qa.proposals; SELECT count(*) FROM qa.clarifications; "
                                      "SELECT count(*) FROM qa.explanations; "
                                      "SELECT count(*) FROM qa.previews; SELECT count(*) FROM qa.publications; "
                                      "SELECT count(*) FROM qa.publication_operations").split()
        assert rows == ["{smoke,login}|t", "0019_agent_tests", "1", "verified|[]|t|t", "0", "0", "0", "0",
                        "0", "0", "0"]
    finally:
        with registry.connect("postgres") as admin:
            admin.execute(f"DROP DATABASE {database} WITH (FORCE)")


def waiting_on_lock(table):
    with registry.connect("postgres") as conn:
        return conn.execute("""
            SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING (pid)
            WHERE a.usename = 'qa_runner' AND NOT l.granted AND l.relation = %s::regclass
        """, (table,)).fetchone()[0] > 0


@pytest.mark.parametrize("text,table", [("Однозначный план после обновления вкладки", "qa.plans"),
                                        ("Нужен вопрос", "qa.events")])
def test_crash_after_answer_does_not_resend(user, db, repos, stand, tmp_path, text, table):
    rules = [{"match": "Однозначный", "answers": [{"answer": plan()}]}, {"match": "вопрос", "answers": [{"answer": QUESTION}]}]
    task = create(user, text, stand["version"])
    with db.transaction():
        db.execute(f"LOCK TABLE {table} IN SHARE MODE")
        process = run_planner(repos, rules, tmp_path)
        try:
            wait_for(lambda: waiting_on_lock(table), bool, 15)
        finally:
            output = stop(process, signal.SIGKILL)
        assert calls(db, task["id"]) == [("sent", None)], output
    process = run_planner(repos, rules, tmp_path)
    try:
        failed = wait_for(task_of(user, task["id"]), settled)
        time.sleep(1)
    finally:
        stop(process)
    assert (failed["status"], failed["reason"]) == ("failed", "outcome_unknown")
    assert calls(db, task["id"]) == [("unknown", "outcome_unknown")]
    assert user.request("GET", f"/api/tasks/{task['id']}/plans") == []


def test_timeout_after_answer_records_call_once(user, db, repos, stand):
    rules = [{"match": "Однозначный", "answers": [{"answer": plan()}]}, {"match": "вопрос", "answers": [{"answer": QUESTION}]}]
    planned = create(user, "Однозначный план после обновления вкладки", stand["version"])
    with db.transaction():
        db.execute("LOCK TABLE qa.plans IN SHARE MODE")
        with planning(repos, rules):
            wait_for(lambda: waiting_on_lock("qa.plans"), bool, 15)
            time.sleep(3)
    with planning(repos, rules):
        failed = wait_for(task_of(user, planned["id"]), settled)
        time.sleep(1)
    asked = create(user, "Нужен вопрос", stand["version"])
    with db.transaction():
        db.execute("LOCK TABLE qa.events IN SHARE MODE")
        with planning(repos, rules):
            wait_for(lambda: waiting_on_lock("qa.events"), bool, 15)
            time.sleep(6)
        assert calls(db, asked["id"]) == [("sent", None)]
    with planning(repos, rules):
        unknown = wait_for(task_of(user, asked["id"]), settled)
        time.sleep(1)
    assert (failed["status"], failed["reason"]) == ("failed", "result_not_saved")
    assert calls(db, planned["id"]) == [("ok", None)]
    assert user.request("GET", f"/api/tasks/{planned['id']}/plans") == []
    assert (unknown["status"], unknown["reason"], unknown["question"]) == ("failed", "outcome_unknown", None)
    assert calls(db, asked["id"]) == [("unknown", "outcome_unknown")]
    retried = decide(user, failed, "retry")
    assert retried["status"] == "planning" and retried["version"] == failed["version"] + 1


@pytest.mark.parametrize("stage", ["reserve", "before_send"])
def test_lost_lease_before_send(user, db, repos, stand, monkeypatch, stage):
    rules = [{"match": "Однозначный", "answers": [{"answer": plan()}]}]
    transport, seen = recording(rules)
    original, paused, proceed = getattr(model_calls, stage), threading.Event(), threading.Event()
    stolen = []

    async def pause(*args, **kwargs):
        if not stolen:
            paused.set()
            await asyncio.to_thread(proceed.wait, 10)
            stolen.append(True)
        return await original(*args, **kwargs)

    monkeypatch.setattr(model_calls, stage, pause)
    task = create(user, "Однозначный план после обновления вкладки", stand["version"])
    with planning(repos, None, transport=transport):
        assert paused.wait(10)
        db.execute("UPDATE qa.tasks SET lease_no = lease_no + 1000, lease_until = clock_timestamp() - interval '1 second'"
                   " WHERE id = %s", (task["id"],))
        before = calls(db, task["id"])
        proceed.set()
        ready = wait_for(task_of(user, task["id"]), settled)
    assert before == ([] if stage == "reserve" else [("reserved", None)])
    assert calls(db, task["id"]) == ([] if stage == "reserve" else [("cancelled", "decision_not_allowed")]) + [("ok", None)]
    assert ready["status"] == "awaiting_approval" and len(seen) == 1
    assert len(user.request("GET", f"/api/tasks/{task['id']}/plans")) == 1


def test_dialog_context_survives_restart(user, db, repos, stand):
    reverse = QUESTION | {"options": QUESTION["options"][::-1]}
    two = plan(criteria=[CRITERION, CRITERION | {"id": "c2", "requirement": "Границы второго критерия."}])
    rules = [
        {"match": "первый вариант", "answers": [{"answer": plan()}]},
        {"match": "втором пункте", "answers": [{"answer": plan()}]},
        {"match": "порядок прямой", "answers": [{"answer": QUESTION}]},
        {"match": "порядок обратный", "answers": [{"answer": reverse}]},
        {"match": "два критерия", "answers": [{"answer": two}]},
    ]
    transport, seen = recording(rules)
    with planning(repos, None, transport=transport):
        direct = create(user, "Модель, порядок прямой", stand["version"])
        inverse = create(user, "Модель, порядок обратный", stand["version"])
        revised = create(user, "Модель после обновления вкладки, два критерия", stand["version"])
        direct, inverse, revised = (wait_for(task_of(user, item["id"]), settled) for item in (direct, inverse, revised))
    with planning(repos, None, transport=transport):
        for item in (direct, inverse):
            decide(user, item, "answer", text="Первый вариант")
        decide(user, revised, "revise", plan_version=1, text="Во втором пункте уточнить границы")
        for item in (direct, inverse, revised):
            wait_for(task_of(user, item["id"]), settled)
    later = {data["task"]: data for data in seen if data["history"]}
    first = later["Модель, порядок прямой"]["history"]
    second = later["Модель, порядок обратный"]["history"]
    assert first == [{"action": "answer", "text": "Первый вариант", "question": direct["question"]}]
    assert second == [{"action": "answer", "text": "Первый вариант", "question": inverse["question"]}]
    assert first[0]["question"] != second[0]["question"]
    assert first[0]["question"].index(QUESTION["options"][0]) < first[0]["question"].index(QUESTION["options"][1])
    assert second[0]["question"].index(QUESTION["options"][1]) < second[0]["question"].index(QUESTION["options"][0])
    edit = later["Модель после обновления вкладки, два критерия"]["history"]
    assert edit == [{"action": "revise", "text": "Во втором пункте уточнить границы", "plan": {
        "version": 1, "criteria": public(two), "data": {"model": "Модель 2"},
    }}]
    history = user.request("GET", f"/api/tasks/{direct['id']}")["history"]
    assert history[0]["question"] == direct["question"] and history[0]["plan_version"] is None
    assert user.request("GET", f"/api/tasks/{revised['id']}")["history"][0]["plan_version"] == 1
    for data in seen:
        assert user.me["id"] not in data["raw"] and user.me["display_name"] not in data["raw"]


def test_author_choice_and_criterion_bounds_in_request(user, db, repos, stand):
    ambiguous = "Проверь сохранение модели"
    explicit = ("В чате введи в поле «Сообщение» текст «Черновик QA» и не отправляй его. Проверь, что сразу после ввода и "
                "после обновления этой же вкладки в поле «Сообщение» остаётся ровно «Черновик QA»")
    draft = {
        "id": "draft", "source": "text", "requirement": "В поле «Сообщение» остаётся ровно «Черновик QA».",
        "precondition": "Выполнен вход.", "action": "Ввести «Черновик QA» без отправки и обновить эту же вкладку.",
        "expected": "Сразу после ввода и после обновления в поле «Сообщение» ровно «Черновик QA».",
        "scope": "Эта же вкладка.",
    }
    rules = [
        {"match": "после обновления той же вкладки", "answers": [{"answer": plan()}]},
        {"match": "сохранение модели", "answers": [{"answer": QUESTION}]},
        {"match": "черновик qa", "answers": [{"answer": plan(None, criteria=[draft],
                                                          data=[{"name": "draft", "value": "Черновик QA"}])}]},
    ]
    transport, seen = recording(rules)
    with planning(repos, None, transport=transport):
        first, second = (create(user, text, stand["version"]) for text in (ambiguous, explicit))
        first, second = (wait_for(task_of(user, item["id"]), settled) for item in (first, second))
        assert (first["status"], first["plan_version"], second["status"]) == ("needs_input", None, "awaiting_approval")
        assert all(option in first["question"] for option in QUESTION["options"])
        decide(user, first, "answer", text="После обновления той же вкладки.")
        answered = wait_for(task_of(user, first["id"]), settled)
    assert answered["status"] == "awaiting_approval"
    assert user.request("GET", f"/api/tasks/{first['id']}/plans")[0]["criteria"] == [CRITERION]
    stored = user.request("GET", f"/api/tasks/{second['id']}/plans")[0]
    assert stored["criteria"] == [draft] and stored["data"] == {"draft": "Черновик QA"}
    assert (calls(db, first["id"]), calls(db, second["id"])) == ([("ok", None)] * 2, [("ok", None)])
    requests = {(data["task"], len(data["history"])): data for data in seen}
    assert set(requests) == {(ambiguous, 0), (explicit, 0), (ambiguous, 1)}
    instructions = providers.payload(providers.PRIMARY, planner.PROMPT, {}, planner.SCHEMA, 1, None)["system"]
    assert {data["instructions"] for data in seen} == {instructions}
    question = requests[ambiguous, 0]
    triggers = {item["scenario_id"]: item["trigger"] for item in question["catalog"]}
    assert (triggers["model-reload"], triggers["model-session-boundary"]) == ("task", "rules")
    assert "model-session-boundary" in question["required"] and "model-session-boundary" not in question["candidates"]
    assert requests[ambiguous, 1]["history"] == [
        {"action": "answer", "text": "После обновления той же вкладки.", "question": first["question"]},
    ]
    for rule in ("выбор автора не выражают", "в том числе к сценариям из", "Не выбирай вариант за автора",
                 "названную автором проверку", "сохраняет названные автором границы", "Не добавляй сетевые запросы",
                 "Логины и пароли в data не добавляй"):
        assert rule in planner.PROMPT
    assert ambiguous.casefold() not in planner.PROMPT.casefold() and "черновик" not in planner.PROMPT.casefold()
    assert not any(scenario in planner.PROMPT for scenario in triggers)


MODEL_QUESTION = planner.compose("question", planner.MODEL_QUESTION, [RELOAD_TITLE, SESSION_TITLE])
SESSION = plan("model-session-boundary", criteria=[CRITERION | {
    "requirement": "После входа второго пользователя в той же вкладке выбрано «Авто».",
    "action": "Выбрать Модель 2, выйти и войти вторым пользователем.", "expected": "Выбрано «Авто».",
}])


class LiveTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner):
        self.inner = inner

    async def handle_async_request(self, request):
        return await self.inner.handle_async_request(request)


def entry(action, text, question=None):
    return SimpleNamespace(action=action, text=text, question=question)


@pytest.mark.parametrize("text,history,chosen", [
    ("Проверь сохранение модели", [], False),
    ("Убедись, что выбранная модель не сбрасывается", [], False),
    ("Проверь сохранение выбранной пользователем модели", [], False),
    ("Проверь сохранение модели для пользователя", [], False),
    ("Проверь входные данные выбора модели", [], False),
    ("Сохраняется ли модель после смены аккаунта?", [], True),
    ("Выбери модель, нажми F5 и проверь выбор", [], True),
    ("Проверь, что выбранная модель сохраняется после обновления вкладки", [], True),
    ("Перезагрузи вкладку и проверь выбранную модель", [], True),
    ("Войди вторым пользователем в той же вкладке и проверь модель", [], True),
    ("Проверь сохранение модели", [entry("answer", "Первый вариант", MODEL_QUESTION)], True),
    ("Проверь сохранение модели", [entry("answer", "2", MODEL_QUESTION)], True),
    ("Проверь сохранение модели", [entry("answer", "После смены пользователя")], True),
    ("Проверь сохранение модели", [entry("revise", "Проверять после обновления вкладки")], True),
    ("Проверь сохранение модели", [entry("answer", "Не знаю", MODEL_QUESTION)], False),
    ("Проверь сохранение модели", [entry("answer", "Повторите вопрос", MODEL_QUESTION)], False),
    ("Проверь сохранение модели", [entry("answer", "Первый вариант", "Какую модель выбрать?\n\n- Модель 1\n- Модель 2")],
     False),
])
def test_model_boundary_named_by_author(text, history, chosen):
    assert planner.boundary_chosen(SimpleNamespace(text=text, history=history)) is chosen


@pytest.mark.parametrize("mode", ["mock", "live"])
def test_model_boundary_from_proposal_becomes_question(user, db, repos, stand, monkeypatch, mode):
    rules = [
        {"match": "первый вариант", "answers": [{"answer": plan()}]},
        {"match": "другим пользователем", "answers": [{"answer": SESSION}]},
        {"match": "сохранение модели", "answers": [{"answer": plan()}]},
        {"match": "не сбрасывается", "answers": [{"answer": SESSION}]},
        {"match": "нажми f5", "answers": [{"answer": plan()}]},
    ]
    transport, seen = recording(rules)
    if mode == "live":
        monkeypatch.setenv("QA_MODEL_MODE", "live")
        monkeypatch.setenv("QA_ANTHROPIC_API_KEY", "test-" + secrets.token_hex(8))
        transport = LiveTransport(transport)
    texts = ("Проверь сохранение модели", "Убедись, что выбранная модель не сбрасывается",
             "Выбери модель, нажми F5 и проверь выбор")
    with planning(repos, None, transport=transport):
        reload, session, explicit = (create(user, text, stand["version"]) for text in texts)
        reload, session, explicit = (wait_for(task_of(user, item["id"]), settled) for item in (reload, session, explicit))
        for task in (reload, session):
            assert (task["mode"], task["status"], task["plan_version"]) == (mode, "needs_input", None)
            assert task["question"] == MODEL_QUESTION and calls(db, task["id"]) == [("ok", None)]
            assert user.request("GET", f"/api/tasks/{task['id']}/plans") == []
            assert events(db, task["id"]) == [("task_created", "planning"), ("task_changed", "needs_input")]
        assert explicit["status"] == "awaiting_approval" and calls(db, explicit["id"]) == [("ok", None)]
        assert len(seen) == 3
        decide(user, reload, "answer", text="Первый вариант")
        decide(user, session, "answer", text="После выхода и входа другим пользователем")
        reload, session = (wait_for(task_of(user, item["id"]), settled) for item in (reload, session))
    assert len(seen) == 5
    for task, proposal in ((reload, plan()), (session, SESSION)):
        assert task["status"] == "awaiting_approval" and calls(db, task["id"]) == [("ok", None)] * 2
        plans = user.request("GET", f"/api/tasks/{task['id']}/plans")
        assert len(plans) == 1 and plans[0]["criteria"] == public(proposal)
        assert proposal["scenario_id"] in {item["scenario_id"] for item in plans[0]["checks"]
                                           if item["selection"] == "required"}
    for table in ("qa.proposals", "qa.researches"):
        assert db.execute(f"SELECT count(*) FROM {table} WHERE task_id = ANY(%s)",
                          ([reload["id"], session["id"], explicit["id"]],)).fetchone() == (0,)


def test_model_boundary_needs_both_catalog_variants(user, db, repos, stand):
    coverage = json.loads(json.dumps(COVERAGE))
    coverage["areas"][2]["scenarios"].remove("model-session-boundary")
    rules = dict(required=True, permanent=True, trigger="rules", users=1, areas=[])
    reduced = commit_files(repos["tests"], {
        "specs/scenarios.json": catalog(
            scenario("auth-session", "tests/auth-session.users.ts", **rules),
            scenario("conversation-isolation", "tests/conversation-isolation.users.ts", **rules),
            scenario("model-catalog", "tests/model-catalog.users.ts", **rules | {"areas": ["models"]}),
            scenario("model-reload", None, required=False, permanent=False, trigger="task", areas=["models"],
                     title=RELOAD_TITLE),
            scenario("chat-reply", None, required=False, permanent=False, trigger="separate_task", areas=["models"]),
        ),
        "coverage-map.json": json.dumps(coverage, ensure_ascii=False).encode(),
    }, "Каталог без смены пользователя")
    db.execute("UPDATE qa.catalog SET catalog_sha = %s, scenario_ids = %s", (reduced, [
        "auth-session", "conversation-isolation", "model-catalog", "model-reload", "chat-reply",
    ]))
    with planning(repos, [{"match": "сохранение модели", "answers": [{"answer": plan()}]}]):
        task = wait_for(task_of(user, create(user, "Проверь сохранение модели", stand["version"])["id"]), settled)
    assert task["status"] == "awaiting_approval" and calls(db, task["id"]) == [("ok", None)]
    assert user.request("GET", f"/api/tasks/{task['id']}/plans")[0]["test_sha"] == reduced


def test_mode_mismatch_is_refused(user, db, repos, stand, monkeypatch):
    rules = [{"match": "режим", "answers": [{"answer": plan()}]}]
    mock = create(user, "режим mock после обновления вкладки", stand["version"])
    monkeypatch.setenv("QA_MODEL_MODE", "live")
    live = create(user, "режим live", stand["version"])
    assert (mock["mode"], live["mode"]) == ("mock", "live")
    transport, seen = recording(rules)
    with planning(repos, None, transport=transport):
        live = wait_for(task_of(user, live["id"]), settled)
        mock = wait_for(task_of(user, mock["id"]), settled)
    assert (live["status"], live["reason"]) == ("failed", "model_configuration")
    assert mock["status"] == "awaiting_approval" and len(seen) == 1
    assert calls(db, live["id"]) == []
    monkeypatch.setenv("QA_MODEL_MODE", "mock")
    queued = create(user, "режим mock в очереди", stand["version"])
    monkeypatch.delenv("QA_OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("QA_ANTHROPIC_API_KEY", raising=False)
    with planning(repos, None):
        queued = wait_for(task_of(user, queued["id"]), settled)
    assert (queued["status"], queued["reason"]) == ("failed", "model_configuration")
    assert calls(db, queued["id"]) == []


BLOCKERS = {
    "reserve": ("reserve", "LOCK TABLE qa.model_calls IN SHARE MODE"),
    "paid": ("before_send", "LOCK TABLE access.settings IN ACCESS EXCLUSIVE MODE"),
    "update": ("before_send", "SELECT id FROM qa.model_calls WHERE task_id = %(task)s AND state = 'reserved' FOR UPDATE"),
}


def lease_state(task_id):
    with registry.connect("postgres") as conn:
        return conn.execute("""
            SELECT EXISTS (SELECT FROM pg_stat_activity WHERE usename = 'qa_runner' AND wait_event_type = 'Lock'),
                   lease_until > clock_timestamp()
            FROM qa.tasks WHERE id = %s
        """, (task_id,)).fetchone()


@pytest.mark.parametrize("wait", list(BLOCKERS))
def test_lease_expires_while_waiting_for_lock(user, db, repos, stand, monkeypatch, wait):
    stage, blocker = BLOCKERS[wait]
    rules = [{"match": "Однозначный", "answers": [{"answer": plan()}]}]
    transport, seen = recording(rules)
    original, paused, proceed = getattr(model_calls, stage), threading.Event(), threading.Event()

    async def pause(*args, **kwargs):
        if not paused.is_set():
            paused.set()
            await asyncio.to_thread(proceed.wait, 10)
        return await original(*args, **kwargs)

    monkeypatch.setattr(model_calls, stage, pause)
    task = create(user, "Однозначный план после обновления вкладки", stand["version"])

    async def stale():
        async with await planner.connect(dsn()) as conn:
            row = await planner.claim(conn, set())
        assert row["id"] == task["id"]
        await planner.job(context(repos, None, True, transport), row["id"], row["lease_no"])

    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(asyncio.run, stale())
        assert paused.wait(10)
        before = db.execute("SELECT version, lease_no FROM qa.tasks WHERE id = %s", (task["id"],)).fetchone()
        with registry.connect("postgres") as holder, holder.transaction():
            holder.execute(blocker, {"task": task["id"]})
            db.execute("UPDATE qa.tasks SET lease_until = clock_timestamp() + interval '700 milliseconds' WHERE id = %s",
                       (task["id"],))
            proceed.set()
            assert wait_for(lambda: lease_state(task["id"]), lambda value: value[0], 2) == (True, True)
            wait_for(lambda: lease_state(task["id"]), lambda value: value[1] is False, 2)
            assert lease_state(task["id"])[0]
            pending = calls(db, task["id"])
        job.result(timeout=15)
    assert pending == ([] if wait == "reserve" else [("reserved", None)])
    assert seen == []
    assert calls(db, task["id"]) == ([] if wait == "reserve" else [("cancelled", "decision_not_allowed")])
    assert db.execute("SELECT version, lease_no, status FROM qa.tasks WHERE id = %s", (task["id"],)).fetchone() == (
        *before, "planning")
    assert db.execute("SELECT count(*) FROM qa.plans WHERE task_id = %s", (task["id"],)).fetchone() == (0,)
    with planning(repos, None, transport=transport):
        ready = wait_for(task_of(user, task["id"]), settled)
    assert ready["status"] == "awaiting_approval" and len(seen) == 1
    assert [state for state, _ in calls(db, task["id"])] == ([] if wait == "reserve" else ["cancelled"]) + ["ok"]
    assert len(user.request("GET", f"/api/tasks/{task['id']}/plans")) == 1
