import asyncio
import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from access.tests import test_registry as registry
from apps.qa.changes.reader import CHAT, TESTS, Repositories
from apps.qa.changes.tests.test_reader import commit_files, init
from apps.qa.runner import generate as files
from app import generator, planner
from conftest import ROOT

E2E = Path(os.environ.get("VIBE_CHAT_E2E_DIR", ROOT.parent / "vibe-chat-e2e"))
MODEL = {"role": "combobox", "name": "Модель"}
MESSAGE = {"role": "textbox", "name": "Сообщение"}
DIALOGS = [{"role": "navigation", "name": "Диалоги"}, {"role": "list"}]
THEME = {"role": "radio", "name": "Тёмная тема", "scope": [{"role": "radiogroup", "name": "Тема оформления"}]}
RENAMED = {"role": "button", "name": "Проверка QA-3.6", "scope": DIALOGS}
TITLE = {"role": "textbox", "name": "Название диалога"}


def criterion(cid, requirement, action, expected):
    return {"id": cid, "source": "text", "requirement": requirement, "precondition": "Выполнен вход.",
            "action": action, "expected": expected, "scope": "Та же вкладка."}


def op(action, target=None, **fields):
    return {"action": action, **({"target": target} if target else {}), **fields}


CASES = {
    "model": {
        "scenario": "model-reload",
        "criteria": [criterion("c1", "После обновления вкладки выбранная модель сохраняется.",
                               "Выбрать текстовую модель и обновить вкладку.", "Выбрана та же модель.")],
        "data": {"initial": "Авто", "model": "Claude Haiku 5.5"},
        "steps": [op("open"), op("text", MODEL, expected="Авто", criterion="c1"),
                  op("select", MODEL, option="Claude Haiku 5.5"),
                  op("text", MODEL, expected="Claude Haiku 5.5", criterion="c1"), op("reload"),
                  op("text", MODEL, expected="Claude Haiku 5.5", criterion="c1")],
        "mismatch": {6: "Авто"},
    },
    "draft": {
        "scenario": None,
        "criteria": [criterion("c1", "Неотправленный текст остаётся в поле после обновления страницы.",
                               "Ввести текст и обновить вкладку.", "В поле «Сообщение» тот же текст.")],
        "data": {"empty": "", "draft": "Черновик QA-3.6"},
        "steps": [op("open"), op("value", MESSAGE, expected="", criterion="c1"),
                  op("fill", MESSAGE, value="Черновик QA-3.6"),
                  op("value", MESSAGE, expected="Черновик QA-3.6", criterion="c1"), op("reload"),
                  op("value", MESSAGE, expected="Черновик QA-3.6", criterion="c1")],
    },
    "rename": {
        "scenario": None,
        "criteria": [criterion("c1", "Переименованный диалог сохраняет название после обновления страницы.",
                               "Создать и переименовать диалог, обновить вкладку.", "В «Диалоги» видно новое название.")],
        "data": {"title": "Проверка QA-3.6"},
        "steps": [op("open"), op("click", {"role": "button", "name": "Новый диалог", "scope": DIALOGS[:1]}),
                  op("click", {"role": "button", "name": "Переименовать диалог «Новый диалог»", "scope": DIALOGS}),
                  op("fill", TITLE, value="Проверка QA-3.6"), op("press", TITLE, key="Enter"),
                  op("visible", RENAMED, criterion="c1"), op("reload"), op("visible", RENAMED, criterion="c1")],
    },
    "theme": {
        "scenario": None,
        "criteria": [criterion("c1", "Тёмная тема остаётся включённой после обновления страницы.",
                               "Включить тёмную тему и обновить вкладку.", "Тёмная тема выбрана.")],
        "data": {},
        "steps": [op("open"), op("checked", THEME, expected=False, criterion="c1"), op("click", THEME),
                  op("checked", THEME, expected=True, criterion="c1"), op("reload"),
                  op("checked", THEME, expected=True, criterion="c1")],
    },
    "catalog": {
        "scenario": "model-catalog",
        "criteria": [criterion("c1", "Группа «Текстовые модели» совпадает с каталогом GET /api/models.",
                               "Открыть список «Модель».", "Варианты совпадают с моделями kind = text и selectable = true.")],
        "data": {"initial": "Авто"},
        "steps": [op("open"), op("click", MODEL), op("optionsEqualCatalog", MODEL, criterion="c1"),
                  op("text", MODEL, expected="Авто", criterion="c1")],
    },
}
NEGATIVE = {
    "only_visible": ("catalog", [op("open"), op("click", MODEL),
                                 op("visible", {"role": "option", "name": "Claude Haiku 5.5"}, criterion="c1")],
                     "catalog_not_compared"),
    "auto": ("model", [op("open"), op("text", MODEL, expected="Авто", criterion="c1"), op("select", MODEL, option="Авто"),
                       op("text", MODEL, expected="Авто", criterion="c1"), op("reload"),
                       op("text", MODEL, expected="Авто", criterion="c1")], "auto_selected"),
    "reselect": ("model", [op("open"), op("text", MODEL, expected="Авто", criterion="c1"),
                           op("select", MODEL, option="Claude Haiku 5.5"),
                           op("text", MODEL, expected="Claude Haiku 5.5", criterion="c1"), op("reload"),
                           op("select", MODEL, option="Claude Haiku 5.5"),
                           op("text", MODEL, expected="Claude Haiku 5.5", criterion="c1")], "value_set_after_reload"),
    "observed": ("model", [op("open"), op("text", MODEL, expected="Авто", criterion="c1"),
                           op("select", MODEL, option="Claude Haiku 5.5"),
                           op("text", MODEL, expected="Claude Haiku 5.5", criterion="c1"), op("reload"),
                           op("text", MODEL, expected="Авто", criterion="c1")], "value_not_set"),
    "own_message": ("reply", [op("open"), op("fill", MESSAGE, value="Привет"),
                              op("value", MESSAGE, expected="Привет", criterion="c1")], "send_count"),
}
CASES["reply"] = {
    "scenario": None,
    "criteria": [criterion("c1", "Чат отвечает на сообщение «Привет».", "Отправить сообщение «Привет».",
                           "Задание завершено, ответ ассистента показан.")],
    "data": {"message": "Привет"}, "steps": [],
}
ACCEPT = {"accepted": True, "reason": "Тест проверяет критерий до и после обновления.",
          "criteria": [{"id": "c1", "checked": True, "reason": "Значение проверено после ключевого действия."}]}
REJECT = {"accepted": False, "reason": "Тест не проверяет ожидаемое значение.",
          "criteria": [{"id": "c1", "checked": False, "reason": "Нет нужного утверждения."}]}


@pytest.fixture(scope="module")
def e2e(tmp_path_factory):
    base = tmp_path_factory.mktemp("generation").resolve()
    tests = init(base / TESTS)
    plain = commit_files(tests, {"README.md": b"tests\n"}, "Без скрипта")
    checker = commit_files(tests, {path: (E2E / path).read_bytes() for path in files.CHECKER_FILES}, "Скрипт проверки")
    broken = commit_files(tests, {"generated/format.mjs": b"export function parse() { throw new Error() }\n"}, "Сбой")
    chat = init(base / CHAT)
    commit_files(chat, {"README.md": b"chat\n"}, "chat")
    return {"repositories": Repositories({CHAT: str(chat), TESTS: str(tests)}),
            "sha": checker, "plain": plain, "broken": broken}


def dsn(role="qa_runner"):
    return make_conninfo(host="127.0.0.1", port=registry.STAND["port"], dbname="vibe", user=role,
                         password=registry.PASSWORDS[role])


class Model:
    def __init__(self, *answers, delay=0, gate=None):
        self.answers, self.delay, self.gate, self.requests = list(answers), delay, gate, []
        self.received = threading.Event()

    def transport(self):
        async def handle(request):
            body = json.loads(request.content)
            anthropic = "messages" in body
            self.requests.append({
                "body": body, "data": json.loads(body["messages"][0]["content"] if anthropic else body["input"]),
                "instructions": body["system" if anthropic else "instructions"], "raw": request.content.decode(),
            })
            entry = self.answers[min(len(self.requests) - 1, len(self.answers) - 1)]
            self.received.set()
            if self.gate is not None:
                assert await asyncio.to_thread(self.gate.wait, 30)
            await asyncio.sleep(self.delay)
            if isinstance(entry, httpx.Response):
                return entry
            text = json.dumps(entry, ensure_ascii=False)
            if anthropic:
                return httpx.Response(200, headers={"request-id": "mock"}, json={
                    "stop_reason": "end_turn",
                    "content": [{"type": "thinking", "thinking": "", "signature": "mock"}, {"type": "text", "text": text}],
                    "usage": {"input_tokens": 100, "cache_read_input_tokens": 0, "output_tokens": 50},
                })
            return httpx.Response(200, headers={"x-request-id": "mock"}, json={
                "status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
                "usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 50},
            })
        return httpx.MockTransport(handle)


def run(e2e, task_id, model=None):
    transport = model.transport() if model else None
    context = generator.Context(dsn(), e2e["repositories"], transport)
    return asyncio.run(generator.process(context, task_id))


def background(e2e, task_id, model):
    box = {}
    thread = threading.Thread(target=lambda: box.update(task=run(e2e, task_id, model)), daemon=True)
    thread.start()
    return thread, box


def make_task(db, user, case, steps=None, *, test_sha, step="research", mismatch=None, mode="mock", research=True):
    spec = CASES[case]
    task_id = "tsk_" + secrets.token_hex(16)
    target = registry.run("qa_runner", """
        SELECT to_jsonb(c) FROM (SELECT environment, version_no, commit_sha, base_sha, release_ref
                                 FROM environments.current() WHERE environment = 'stage') c
    """)[0][0]
    seq = registry.run("qa_runner", """
        SELECT s.suspension_seq FROM qa.profiles p, access.account_status(p.account_id) s WHERE p.id = %s
    """, (user.me["id"],))[0][0]
    scenario = spec["scenario"] or task_id
    checks = [{"scenario_id": "smoke", "selection": "required", "reason": "Обязательный минимум.", "has_test": True},
              {"scenario_id": scenario, "selection": "required", "has_test": False,
               "reason": "Сценарий задачи." if spec["scenario"] else "Новый тест задачи: сценария в каталоге нет."}]
    with db.transaction():
        db.execute("""
            INSERT INTO qa.tasks (id, author_id, author_name, suspension_seq, kind, text, target, mode, status, step,
                                  plan_version)
            VALUES (%s, %s, %s, %s, 'text', %s, %s, %s, 'generating', %s, 1)
        """, (task_id, user.me["id"], user.me["display_name"], seq, "Секретный текст задачи " + case, Jsonb(target),
              mode, step))
        db.execute("""
            INSERT INTO qa.plans (task_id, version, status, approved_by, approved_at, target, test_sha, rules_sha,
                                  diff_known, criteria, checks, data)
            VALUES (%s, 1, 'approved', %s, now(), %s, %s, %s, true, %s, %s, %s)
        """, (task_id, Jsonb({"id": user.me["id"], "display_name": user.me["display_name"]}), Jsonb(target), test_sha,
              "e" * 40, Jsonb(spec["criteria"]), Jsonb(checks), Jsonb(spec["data"])))
    if research:
        add_research(db, task_id, steps if steps is not None else spec["steps"], mismatch or spec.get("mismatch", {}), target)
    return task_id


def add_research(db, task_id, steps, mismatch, target=None, plan_version=1):
    target = target or db.execute("SELECT target FROM qa.tasks WHERE id = %s", (task_id,)).fetchone()[0]
    operations = [{"index": 1, "op": {"action": "click", "target": {"role": "button", "name": "Неверное имя"}},
                   "status": "unresolved", "reason": "not_found", "expected": None, "observed": None}]
    for index, item in enumerate(steps, 1):
        expected = item.get("expected")
        status = "mismatch" if index in mismatch else "ok"
        operations.append({"index": index + 1, "op": item, "criterion": item.get("criterion"),
                           "expected_source": "plan" if item["action"] in ("text", "value") else None,
                           "status": status, "reason": None, "expected": expected,
                           "observed": mismatch.get(index, expected), "truncated": False})
    research_id = "rsh_" + secrets.token_hex(12)
    db.execute("""
        INSERT INTO qa.researches (id, task_id, plan_version, environment, target, lease_until, status, outcome,
                                   finished_at, result)
        VALUES (%s, %s, %s, 'stage', %s, NULL, 'finished', 'done', clock_timestamp(), %s)
    """, (research_id, task_id, plan_version, Jsonb(target), Jsonb({"operations": operations, "login": "test-0123456789abcdef"})))
    return research_id


def state(db, task_id):
    return db.execute("SELECT status, step, reason, test_id, version FROM qa.tasks WHERE id = %s", (task_id,)).fetchone()


def stored(db, test_id):
    return db.execute("""
        SELECT status, structure_ok, review_ok, review_reason, content, file_sha256, assertions, observations, path, scenario_id
        FROM qa.tests WHERE id = %s
    """, (test_id,)).fetchone()


def calls(db, task_id):
    return db.execute("SELECT purpose, state, reason FROM qa.model_calls WHERE task_id = %s ORDER BY id",
                      (task_id,)).fetchall()


def no_runs(db, task_id):
    assert db.execute("SELECT count(*) FROM qa.runs WHERE task_id = %s", (task_id,)).fetchone() == (0,)


@pytest.mark.parametrize("case", ["model", "draft", "rename", "theme", "catalog"])
def test_five_sequences_are_generated_and_verified(user, db, e2e, case):
    task_id = make_task(db, user, case, test_sha=e2e["sha"])
    model = Model(ACCEPT)
    task = run(e2e, task_id, model)
    assert (task.status, task.step, task.reason) == ("generating", "start", None)
    status, structure, review, reason, content, sha, assertions, observations, path, scenario = stored(db, task.test_id)
    assert (status, structure, review) == ("verified", True, True)
    assert reason.startswith(ACCEPT["reason"])
    assert hashlib.sha256(content).hexdigest() == sha
    assert content == files.render(files.title_for({"criteria": CASES[case]["criteria"]}), CASES[case]["steps"])
    assert "Неверное имя".encode() not in content
    assert scenario == (CASES[case]["scenario"] or task_id) and path == f"tests/{scenario}.generated.users.ts"
    assert [item["criterion_id"] for item in assertions] == [s["criterion"] for s in CASES[case]["steps"] if "criterion" in s]
    assert calls(db, task_id) == [("verify", "ok", None)]
    [request] = model.requests
    assert set(request["data"]) == {"file", "criteria", "data", "methods"}
    assert request["data"]["file"].encode() == content
    assert request["data"]["criteria"] == CASES[case]["criteria"]
    assert request["data"]["data"] == CASES[case]["data"]
    assert request["data"]["methods"] == list(generator.METHODS)
    for secret in ("Секретный текст задачи", "test-0123456789abcdef", "Неверное имя", "rsh_", task_id, user.me["display_name"]):
        assert secret not in request["raw"]
    assert db.execute("SELECT structure_ok, review_ok, call_id IS NOT NULL FROM qa.verifications WHERE task_id = %s",
                      (task_id,)).fetchall() == [(True, True, True)]
    no_runs(db, task_id)
    if case == "model":
        assert observations == [{"step": 6, "assertion_id": "a6", "criterion_id": "c1", "expected_source": "plan",
                                 "expected": "Claude Haiku 5.5", "observed": "Авто", "truncated": False}]
        assert '"a6", "c1", {"role":"combobox","name":"Модель"}, "Claude Haiku 5.5"'.encode() in content
    events = db.execute("SELECT type, status FROM qa.events WHERE task_id = %s ORDER BY seq", (task_id,)).fetchall()
    assert events == [("task_changed", "generating"), ("test_changed", "generated"), ("task_changed", "generating"),
                      ("test_changed", "verified"), ("task_changed", "generating")]


@pytest.mark.parametrize("name", list(NEGATIVE))
def test_unfit_tests_are_rejected_before_model(user, db, e2e, name):
    case, steps, code = NEGATIVE[name]
    task_id = make_task(db, user, case, steps, test_sha=e2e["sha"])
    model = Model(ACCEPT)
    task = run(e2e, task_id, model)
    assert (task.status, task.step, task.reason) == ("failed", "verify", "test_rejected")
    status, structure, review, reason, *_ = stored(db, task.test_id)
    assert (status, structure, review) == ("rejected", False, None)
    assert f"({code})" in reason
    assert model.requests == [] and calls(db, task_id) == []
    no_runs(db, task_id)


def tamper(db, task_id, data, assertions=None, observations=()):
    test_id = db.execute("SELECT test_id FROM qa.tasks WHERE id = %s", (task_id,)).fetchone()[0]
    original = db.execute("SELECT assertions FROM qa.tests WHERE id = %s", (test_id,)).fetchone()
    research = add_research(db, task_id, [], {})
    forged = "tst_" + secrets.token_hex(16)
    db.execute("""
        INSERT INTO qa.tests (id, task_id, plan_version, scenario_id, status, path, file_sha256, assertions, content,
                              research_id, observations)
        VALUES (%s, %s, 1, 'model-reload', 'generated', 'tests/model-reload.generated.users.ts', %s, %s, %s, %s, %s)
    """, (forged, task_id, hashlib.sha256(data).hexdigest(), Jsonb(assertions or original[0]), data, research,
          Jsonb(list(observations))))
    db.execute("UPDATE qa.tasks SET test_id = %s WHERE id = %s", (forged, task_id))
    return forged


def generated(db, user, e2e):
    task_id = make_task(db, user, "model", test_sha=e2e["sha"])
    db.execute("UPDATE access.settings SET paid_allowed = false")
    try:
        run(e2e, task_id, Model(ACCEPT))
    finally:
        db.execute("UPDATE access.settings SET paid_allowed = true")
    assert state(db, task_id)[:3] == ("failed", "verify", "paid_operations_stopped")
    db.execute("UPDATE qa.tasks SET status = 'generating', reason = NULL WHERE id = %s", (task_id,))
    return task_id, stored(db, state(db, task_id)[3])[4].decode()


@pytest.mark.parametrize("name,change,code", [
    ("код как текст", lambda text: text.replace("  await chat.reload()\n", "  await chat.reload()\n  page.keyboard.press('Enter')\n"), "invalid_line"),
    ("код как конструкция", lambda text: text.replace('"Claude Haiku 5.5")\n', '"Claude Haiku 5.5"); page.keyboard.press("Enter")\n', 1), "invalid_arguments"),
    ("кавычки", lambda text: text.replace('"Авто"', "'Авто'"), "invalid_arguments"),
    ("перенос строки", lambda text: text.replace('"Авто")', '"Авто"\n)'), "invalid_line"),
    ("Unicode", lambda text: text.replace("Авто", "\\u0410вто"), "not_canonical"),
    ("шаблонная строка", lambda text: text.replace('"Авто"', "`Авто`"), "invalid_arguments"),
])
def test_checker_rejects_forged_file(user, db, e2e, name, change, code):
    task_id, text = generated(db, user, e2e)
    test_id = tamper(db, task_id, change(text).encode())
    model = Model(ACCEPT)
    task = run(e2e, task_id, model)
    assert (task.status, task.reason, task.test_id) == ("failed", "test_rejected", test_id)
    status, structure, review, reason, *_ = stored(db, test_id)
    assert (status, structure, review) == ("rejected", False, None)
    assert f"отклонил файл: {code}" in reason, reason
    assert model.requests == [] and calls(db, task_id) == []


@pytest.mark.parametrize("name,change,code", [
    ("подмена аргумента", lambda text: text.replace('"Claude Haiku 5.5")\n})', '"Claude Haiku 6")\n})'), "expected_not_in_plan"),
    ("лишний вызов", lambda text: text.replace("})\n", '  await chat.click({"role":"button","name":"Новый диалог"})\n})\n'), "no_assertion_after_action"),
    ("неверная связь с критерием", lambda text: text.replace('"a6", "c1"', '"a6", "c2"'), "assertion_link"),
])
def test_structure_rejects_substitution(user, db, e2e, name, change, code):
    task_id, text = generated(db, user, e2e)
    forged = change(text)
    assert forged != text
    test_id = tamper(db, task_id, forged.encode())
    model = Model(ACCEPT)
    task = run(e2e, task_id, model)
    assert (task.status, task.reason) == ("failed", "test_rejected")
    assert f"({code})" in stored(db, test_id)[3]
    assert model.requests == []


def test_negative_answer_and_repeat_without_new_call(user, db, e2e):
    task_id = make_task(db, user, "model", test_sha=e2e["sha"])
    model = Model(REJECT)
    task = run(e2e, task_id, model)
    assert (task.status, task.reason) == ("failed", "test_rejected")
    status, structure, review, reason, content, sha, *_ = stored(db, task.test_id)
    assert (status, structure, review) == ("rejected", True, False)
    assert reason.startswith(REJECT["reason"]) and "c1: не проверен" in reason
    first = task.test_id
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "retry", "expected_version": task.version, "idempotency_key": secrets.token_hex(8)})
    assert state(db, task_id)[:4] == ("generating", "research", None, None)
    add_research(db, task_id, CASES["model"]["steps"], CASES["model"]["mismatch"])
    again = run(e2e, task_id, model)
    assert again.test_id != first and (again.status, again.reason) == ("failed", "test_rejected")
    assert stored(db, again.test_id)[:3] == ("rejected", True, False)
    assert stored(db, again.test_id)[5] == sha
    assert len(model.requests) == 1 and calls(db, task_id) == [("verify", "ok", None)]
    assert db.execute("SELECT count(*) FROM qa.verifications WHERE task_id = %s", (task_id,)).fetchone() == (1,)

    other = make_task(db, user, "model", test_sha=e2e["sha"])
    accepting = Model(ACCEPT)
    assert run(e2e, other, accepting).step == "start"
    assert stored(db, state(db, other)[3])[5] == sha and len(accepting.requests) == 1


def test_new_plan_version_needs_new_decision(user, db, e2e):
    task_id = make_task(db, user, "model", test_sha=e2e["sha"])
    assert run(e2e, task_id, Model(REJECT)).reason == "test_rejected"
    db.execute("UPDATE qa.plans SET status = 'superseded' WHERE task_id = %s", (task_id,))
    db.execute("""
        INSERT INTO qa.plans (task_id, version, status, approved_at, target, test_sha, rules_sha, diff_known, criteria, checks, data)
        SELECT task_id, 2, 'approved', now(), target, test_sha, rules_sha, diff_known, criteria, checks, data
        FROM qa.plans WHERE task_id = %s AND version = 1
    """, (task_id,))
    db.execute("UPDATE qa.tasks SET status = 'generating', step = 'research', plan_version = 2, test_id = NULL, reason = NULL"
               " WHERE id = %s", (task_id,))
    add_research(db, task_id, CASES["model"]["steps"], {}, plan_version=2)
    model = Model(ACCEPT)
    task = run(e2e, task_id, model)
    assert task.step == "start" and len(model.requests) == 1
    assert db.execute("SELECT plan_version, review_ok FROM qa.verifications WHERE task_id = %s ORDER BY plan_version",
                      (task_id,)).fetchall() == [(1, False), (2, True)]


def test_invalid_and_unknown_answers(user, db, e2e):
    task_id = make_task(db, user, "model", test_sha=e2e["sha"])
    wrong = dict(ACCEPT, criteria=[{"id": "c9", "checked": True, "reason": "x"}])
    inconsistent = dict(ACCEPT, criteria=[{"id": "c1", "checked": False, "reason": "x"}])
    model = Model(wrong, inconsistent)
    task = run(e2e, task_id, model)
    assert (task.status, task.reason) == ("failed", "invalid_response")
    assert stored(db, task.test_id)[:3] == ("generated", None, None)
    assert calls(db, task_id) == [("verify", "failed", "invalid_response"), ("verify", "failed", "invalid_response")]
    assert "Предыдущий ответ отклонён" in model.requests[1]["instructions"]

    unknown = make_task(db, user, "draft", test_sha=e2e["sha"])
    task = run(e2e, unknown, Model(httpx.Response(500, json={"error": {"type": "server_error"}})))
    assert (task.status, task.reason) == ("failed", "outcome_unknown")
    assert calls(db, unknown) == [("verify", "unknown", "outcome_unknown")]
    user.request("POST", f"/api/tasks/{unknown}/decisions", {
        "action": "retry", "expected_version": task.version, "idempotency_key": secrets.token_hex(8)},
        status=409, error="outcome_unknown")
    assert db.execute("SELECT count(*) FROM qa.verifications WHERE task_id IN (%s, %s)", (task_id, unknown)).fetchone() == (0,)


def wait_for(read, done, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = read()
        if done(value):
            return value
        time.sleep(0.1)
    raise AssertionError(read())


def planner_pass(e2e):
    async def main():
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(1.5, stop.set)
        await planner.serve(planner.Context(dsn(), e2e["repositories"], None, None), stop)
    asyncio.run(main())


def test_planner_start_keeps_generation_lease(user, db, e2e):
    task_id = make_task(db, user, "model", test_sha=e2e["sha"])
    model = Model(ACCEPT, delay=3)
    thread, _ = background(e2e, task_id, model)
    wait_for(lambda: calls(db, task_id), lambda rows: rows == [("verify", "sent", None)])
    planner_pass(e2e)
    thread.join(20)
    assert state(db, task_id)[:3] == ("generating", "start", None)
    assert len(model.requests) == 1 and calls(db, task_id) == [("verify", "ok", None)]
    assert db.execute("SELECT count(*) FROM qa.verifications WHERE task_id = %s", (task_id,)).fetchone() == (1,)


@pytest.mark.parametrize("loss", ["stale", "expired"])
def test_lost_lease_does_not_resend(user, db, e2e, loss):
    task_id = make_task(db, user, "model", test_sha=e2e["sha"])
    model = Model(ACCEPT, delay=3)
    thread, _ = background(e2e, task_id, model)
    wait_for(lambda: calls(db, task_id), lambda rows: rows == [("verify", "sent", None)])
    if loss == "stale":
        db.execute("UPDATE qa.tasks SET lease_no = lease_no + 1000, lease_until = clock_timestamp() + interval '1 second'"
                   " WHERE id = %s", (task_id,))
    else:
        db.execute("UPDATE qa.tasks SET lease_until = clock_timestamp() - interval '1 second' WHERE id = %s", (task_id,))
    thread.join(20)
    version = state(db, task_id)[4]
    assert state(db, task_id)[:2] == ("generating", "verify")
    assert calls(db, task_id) == [("verify", "ok", None)] and len(model.requests) == 1
    again = run(e2e, task_id, model)
    assert (again.status, again.step, again.reason) == ("failed", "verify", "result_not_saved")
    assert len(model.requests) == 1 and calls(db, task_id) == [("verify", "ok", None)]
    assert db.execute("SELECT count(*) FROM qa.verifications WHERE task_id = %s", (task_id,)).fetchone() == (0,)
    assert again.version == version + 1
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "retry", "expected_version": again.version, "idempotency_key": secrets.token_hex(8)})
    assert state(db, task_id)[:2] == ("generating", "verify")
    final = run(e2e, task_id, model)
    assert (final.status, final.step) == ("generating", "start")
    assert len(model.requests) == 2 and calls(db, task_id) == [("verify", "ok", None), ("verify", "ok", None)]
    assert db.execute("SELECT count(DISTINCT task_version) FROM qa.model_calls WHERE task_id = %s",
                      (task_id,)).fetchone() == (2,)


@pytest.mark.parametrize("interruption", ["cancel", "suspend", "stale"])
def test_interruption_during_call(user, db, e2e, interruption):
    task_id = make_task(db, user, "theme", test_sha=e2e["sha"])
    model = Model(ACCEPT, delay=3)
    thread, box = background(e2e, task_id, model)
    wait_for(lambda: calls(db, task_id), lambda rows: rows == [("verify", "sent", None)])
    if interruption == "cancel":
        current = user.request("GET", f"/api/tasks/{task_id}")
        user.request("POST", f"/api/tasks/{task_id}/decisions", {
            "action": "cancel", "expected_version": current["version"], "idempotency_key": secrets.token_hex(8)})
    elif interruption == "suspend":
        for action in ("suspend", "resume"):
            assert registry.set_state(user.credentials["login"], action) == "ok"
    else:
        db.execute("UPDATE qa.tasks SET lease_no = lease_no + 1000 WHERE id = %s", (task_id,))
    thread.join(20)
    assert not thread.is_alive()
    test_id = state(db, task_id)[3]
    assert stored(db, test_id)[:3] == ("generated", None, None)
    assert db.execute("SELECT count(*) FROM qa.verifications WHERE task_id = %s", (task_id,)).fetchone() == (0,)
    no_runs(db, task_id)
    if interruption == "stale":
        assert state(db, task_id)[:2] == ("generating", "verify")
        assert calls(db, task_id) == [("verify", "ok", None)]
    else:
        assert state(db, task_id)[0] == "cancelled"
        assert calls(db, task_id)[0][1] in ("unknown", "ok")


def test_checker_unavailable_and_mode(user, db, e2e):
    for sha in (e2e["plain"], e2e["broken"]):
        task_id = make_task(db, user, "model", test_sha=sha)
        model = Model(ACCEPT)
        task = run(e2e, task_id, model)
        assert (task.status, task.reason) == ("failed", "check_unavailable")
        assert stored(db, task.test_id)[0] == "generated" and model.requests == []
    live = make_task(db, user, "model", test_sha=e2e["sha"], mode="live")
    task = run(e2e, live, Model(ACCEPT))
    assert (task.status, task.reason) == ("failed", "model_configuration")
    assert calls(db, live) == []


def test_steps_check_state_and_access(user, db, e2e):
    missing = make_task(db, user, "model", test_sha=e2e["sha"], research=False, step="generate")
    assert run(e2e, missing, Model(ACCEPT)).reason == "research_missing"
    waiting = make_task(db, user, "model", test_sha=e2e["sha"], research=False)
    assert run(e2e, waiting, Model(ACCEPT)).step == "research"
    assert db.execute("SELECT count(*) FROM qa.tests WHERE task_id = %s", (waiting,)).fetchone() == (0,)
    other = make_task(db, user, "model", test_sha=e2e["sha"])
    db.execute("UPDATE qa.tasks SET lease_no = nextval('qa.task_leases'), lease_until = now() + interval '1 minute'"
               " WHERE id = %s", (other,))
    assert run(e2e, other, Model(ACCEPT)) is None
    suspended = make_task(db, user, "model", test_sha=e2e["sha"])
    assert registry.set_state(user.credentials["login"], "suspend") == "ok"
    try:
        task = run(e2e, suspended, Model(ACCEPT))
        assert task.status == "cancelled" and task.cancel.reason == "access_suspended"
        assert db.execute("SELECT count(*) FROM qa.tests WHERE task_id = %s", (suspended,)).fetchone() == (0,)
    finally:
        assert registry.set_state(user.credentials["login"], "resume") == "ok"


def test_file_download_and_permissions(user, clients, db, e2e):
    task_id = make_task(db, user, "draft", test_sha=e2e["sha"])
    task = run(e2e, task_id, Model(ACCEPT))
    content = stored(db, task.test_id)[4]
    other = clients().login()
    for client in (user, other):
        with client.connect("GET", f"/api/tests/{task.test_id}/file") as response:
            assert response.status == 200
            assert response.read() == content
            assert response.getheader("Content-Type") == "text/plain; charset=utf-8"
            assert response.getheader("Content-Disposition") == f'attachment; filename="{task_id}.generated.users.ts"'
            assert response.getheader("X-Content-Type-Options") == "nosniff"
    [listed] = user.request("GET", f"/api/tasks/{task_id}/tests")
    assert listed["file_sha256"] == hashlib.sha256(content).hexdigest() and listed["status"] == "verified"
    assert "content" not in listed and listed["observations"] == []
    anonymous = clients()
    anonymous.request("GET", f"/api/tests/{task.test_id}/file", status=401, error="unauthorized")
    user.request("GET", "/api/tests/tst_missing/file", status=404, error="not_found")
    saved = user.create()
    user.request("GET", f"/api/tests/{saved['test_id']}/file", status=403, error="file_withheld")
    leaked = content.replace("Черновик QA-3.6".encode(), b"sk-ant-" + b"a" * 20)
    forged = tamper(db, task_id, leaked)
    user.request("GET", f"/api/tests/{forged}/file", status=403, error="file_withheld")
    user.request("GET", f"/api/tests/{task.test_id}/file?raw=1", status=422, error="validation_error")


def test_database_rules(user, db, e2e):
    task_id = make_task(db, user, "draft", test_sha=e2e["sha"])
    task = run(e2e, task_id, Model(ACCEPT))
    with registry.connect("qa_runner") as runner:
        for query in ("UPDATE qa.tests SET content = 'x'", "UPDATE qa.tests SET file_sha256 = repeat('0', 64)",
                      "UPDATE qa.verifications SET review_ok = false", "DELETE FROM qa.verifications",
                      "DELETE FROM qa.tests"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                runner.execute(query)
        with pytest.raises(psycopg.errors.CheckViolation):
            runner.execute("UPDATE qa.tests SET status = 'rejected' WHERE id = %s", (task.test_id,))
    with registry.connect("qa_api") as api:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            api.execute("INSERT INTO qa.tests (id, task_id, plan_version, scenario_id, status, path, file_sha256, "
                        "assertions, content) VALUES ('tst_x', %s, 1, 'x', 'generated', 'tests/x.generated.users.ts', %s, '[]', 'x')",
                        (task_id, "0" * 64))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            api.execute("INSERT INTO qa.verifications VALUES (%s, 1, %s, true, true, 'x', NULL)", (task_id, "0" * 64))
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("""
            INSERT INTO qa.tests (id, task_id, plan_version, scenario_id, status, path, file_sha256, assertions, content, research_id)
            SELECT 'tst_bad', task_id, 1, 'x', 'generated', 'tests/x.generated.users.ts', repeat('0', 64), '[]', 'x', research_id
            FROM qa.tests WHERE id = %s
        """, (task.test_id,))


def test_generated_test_needs_matching_decision(user, db, e2e):
    task_id = make_task(db, user, "model", test_sha=e2e["plain"])
    task = run(e2e, task_id, Model(ACCEPT))
    assert task.reason == "check_unavailable"
    test_id, sha = task.test_id, stored(db, task.test_id)[5]
    updates = [
        ("status = 'verified'", ()),
        ("status = 'rejected'", ()),
        ("status = 'verified', structure_ok = true", ()),
        ("status = 'verified', structure_ok = true, review_ok = NULL, review_reason = 'x', checked_at = now()", ()),
        ("status = 'rejected', structure_ok = NULL, review_ok = false, review_reason = 'x', checked_at = now()", ()),
        ("status = 'verified', structure_ok = true, review_ok = true, review_reason = 'x', checked_at = now()", ()),
        ("status = 'rejected', structure_ok = false, review_ok = NULL, review_reason = 'x', checked_at = now()", ()),
    ]
    with registry.connect("qa_runner") as runner:
        for change, params in updates:
            with pytest.raises(psycopg.errors.CheckViolation), runner.transaction():
                runner.execute(f"UPDATE qa.tests SET {change} WHERE id = %s", (*params, test_id))
        with pytest.raises(psycopg.errors.CheckViolation), runner.transaction():
            runner.execute("""
                INSERT INTO qa.tests (id, task_id, plan_version, scenario_id, status, path, file_sha256, assertions,
                                      content, research_id, structure_ok, review_ok, review_reason, checked_at)
                SELECT 'tst_forged', task_id, plan_version, scenario_id, 'verified', path, file_sha256, assertions,
                       content, %s, true, true, 'x', now()
                FROM qa.tests WHERE id = %s
            """, (add_research(db, task_id, [], {}), test_id))
        decision = runner.execute("""
            INSERT INTO qa.verifications (task_id, plan_version, file_sha256, structure_ok, review_ok, reason)
            VALUES (%s, 1, %s, false, NULL, 'Отказ структуры') RETURNING checked_at
        """, (task_id, sha)).fetchone()[0]
        for review_ok, structure_ok in ((True, True), (None, True)):
            with pytest.raises(psycopg.errors.CheckViolation), runner.transaction():
                runner.execute("""
                    UPDATE qa.tests SET status = 'verified', structure_ok = %s, review_ok = %s,
                           review_reason = 'Отказ структуры', checked_at = %s WHERE id = %s
                """, (structure_ok, review_ok, decision, test_id))
        runner.execute("""
            UPDATE qa.tests SET status = 'rejected', structure_ok = false, review_ok = NULL,
                   review_reason = 'Отказ структуры', checked_at = %s WHERE id = %s
        """, (decision, test_id))
        with pytest.raises(psycopg.errors.CheckViolation):
            runner.execute("INSERT INTO qa.verifications (task_id, plan_version, file_sha256, structure_ok, review_ok, reason) "
                           "VALUES (%s, 1, %s, true, NULL, 'x')", (task_id, "1" * 64))
    assert stored(db, test_id)[:3] == ("rejected", False, None)
    saved = user.create()
    assert db.execute("SELECT status, structure_ok, review_ok FROM qa.tests WHERE id = %s",
                      (saved["test_id"],)).fetchone() == ("verified", True, None)


def test_retry_waits_for_new_research(user, db, e2e):
    task_id = make_task(db, user, "model", test_sha=e2e["sha"])
    model = Model(REJECT, ACCEPT)
    task = run(e2e, task_id, model)
    assert task.reason == "test_rejected" and len(model.requests) == 1
    first = task.test_id
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "retry", "expected_version": task.version, "idempotency_key": secrets.token_hex(8)})
    waiting = run(e2e, task_id, model)
    assert (waiting.status, waiting.step, waiting.test_id) == ("generating", "research", None)
    assert db.execute("SELECT count(*) FROM qa.tests WHERE task_id = %s", (task_id,)).fetchone() == (1,)
    assert len(model.requests) == 1
    assert stored(db, first)[3].startswith(REJECT["reason"])
    add_research(db, task_id, CASES["model"]["steps"], CASES["model"]["mismatch"])
    same = run(e2e, task_id, model)
    assert same.reason == "test_rejected" and len(model.requests) == 1
    assert stored(db, same.test_id)[5] == stored(db, first)[5]
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "retry", "expected_version": same.version, "idempotency_key": secrets.token_hex(8)})
    changed = CASES["model"]["steps"] + [op("hidden", {"role": "heading", "name": "Вход в vibe-chat"}, criterion="c1")]
    add_research(db, task_id, changed, CASES["model"]["mismatch"])
    final = run(e2e, task_id, model)
    assert (final.status, final.step) == ("generating", "start") and len(model.requests) == 2
    research = db.execute("SELECT research_id FROM qa.tests WHERE task_id = %s ORDER BY created_at", (task_id,)).fetchall()
    assert len({row[0] for row in research}) == 3


SECRET = "sk-ant-" + "a" * 20
SAFE = "\"); page.keyboard.press('Enter'); //"


def draft_steps(value):
    return [op("open"), op("value", MESSAGE, expected="", criterion="c1"), op("fill", MESSAGE, value=value),
            op("value", MESSAGE, expected=value, criterion="c1"), op("reload"),
            op("value", MESSAGE, expected=value, criterion="c1")]


def test_unsafe_values_are_not_sent_or_shown(user, clients, db, e2e):
    in_file = make_task(db, user, "draft", draft_steps(SECRET), test_sha=e2e["sha"])
    db.execute("UPDATE qa.plans SET data = %s WHERE task_id = %s", (Jsonb({"empty": "", "draft": SECRET}), in_file))
    model = Model(ACCEPT)
    task = run(e2e, in_file, model)
    assert (task.status, task.step, task.reason, task.test_id) == ("failed", "generate", "unsafe_content", None)
    assert model.requests == [] and calls(db, in_file) == []

    in_criterion = make_task(db, user, "draft", test_sha=e2e["sha"])
    db.execute("UPDATE qa.plans SET criteria = jsonb_set(criteria, '{0,expected}', to_jsonb(%s::text)) WHERE task_id = %s",
               (SECRET, in_criterion))
    task = run(e2e, in_criterion, model)
    assert (task.status, task.reason) == ("failed", "test_rejected")
    assert stored(db, task.test_id)[:4] == ("rejected", False, None, generator.UNSAFE)
    assert model.requests == [] and calls(db, in_criterion) == []

    safe = make_task(db, user, "draft", draft_steps(SAFE), test_sha=e2e["sha"])
    db.execute("UPDATE qa.plans SET data = %s WHERE task_id = %s", (Jsonb({"empty": "", "draft": SAFE}), safe))
    task = run(e2e, safe, model)
    assert task.step == "start" and len(model.requests) == 1
    assert SAFE in model.requests[0]["data"]["file"]

    task_id, _ = generated(db, user, e2e)
    clean = stored(db, state(db, task_id)[3])
    leaked = [dict(item, condition=f"{item['condition']} {SECRET}") for item in clean[6]]
    forged = tamper(db, task_id, clean[4], leaked, [{"step": 6, "assertion_id": "a6", "criterion_id": "c1",
                                                    "expected_source": "plan", "expected": SECRET, "observed": "Авто",
                                                    "truncated": False}])
    other = clients().login()
    for client in (user, other):
        listed = client.request("GET", f"/api/tasks/{task_id}/tests")
        assert SECRET not in json.dumps(listed, ensure_ascii=False)
        [item] = [row for row in listed if row["id"] == forged]
        assert {a["condition"] for a in item["assertions"]} == {"Скрыто: значение не прошло проверку безопасности."}
        assert item["observations"][0]["expected"] is None
    safe_tests = user.request("GET", f"/api/tasks/{safe}/tests")
    assert any(SAFE in a["condition"] for a in safe_tests[0]["assertions"])
    task = run(e2e, task_id, model)
    assert (task.status, task.reason) == ("failed", "test_rejected")
    assert stored(db, forged)[3] == generator.UNSAFE and len(model.requests) == 1


def test_initial_state_and_answer_word_on_research(user, db, e2e):
    auto_steps = [op("open"), op("text", MODEL, expected="Claude Haiku 5.5", criterion="c1"),
                  op("select", MODEL, option="Авто"), op("text", MODEL, expected="Авто", criterion="c1"), op("reload"),
                  op("text", MODEL, expected="Авто", criterion="c1")]
    auto = make_task(db, user, "model", auto_steps, test_sha=e2e["sha"], mismatch={2: "Авто"})
    model = Model(ACCEPT)
    task = run(e2e, auto, model)
    assert task.reason == "test_rejected" and "(auto_selected)" in stored(db, task.test_id)[3]
    assert stored(db, task.test_id)[7][0]["observed"] == "Авто"
    short = [op("open"), op("click", THEME), op("checked", THEME, expected=True, criterion="c1"), op("reload"),
             op("checked", THEME, expected=True, criterion="c1")]
    theme = make_task(db, user, "theme", short, test_sha=e2e["sha"])
    assert run(e2e, theme, model).step == "start"
    matches = make_task(db, user, "draft", test_sha=e2e["sha"])
    db.execute("UPDATE qa.plans SET criteria = jsonb_set(criteria, '{0,expected}', to_jsonb(%s::text)) WHERE task_id = %s",
               ("Значение поля «Сообщение» соответствует введённому тексту.", matches))
    assert run(e2e, matches, model).step == "start"
    assert len(model.requests) == 2


def test_concurrent_executor_after_lease_change_does_not_resend(user, db, e2e, monkeypatch):
    task_id = make_task(db, user, "model", test_sha=e2e["sha"])
    gate, entered, release = threading.Event(), threading.Event(), threading.Event()
    model = Model(ACCEPT, gate=gate)
    first, _ = background(e2e, task_id, model)
    assert model.received.wait(20)
    assert calls(db, task_id) == [("verify", "sent", None)]
    version = state(db, task_id)[4]
    db.execute("UPDATE qa.tasks SET lease_until = clock_timestamp() - interval '1 second' WHERE id = %s", (task_id,))
    real = files.check_file

    def held(*args):
        result = real(*args)
        entered.set()
        assert release.wait(30)
        return result

    monkeypatch.setattr(generator.files, "check_file", held)
    second, box = background(e2e, task_id, model)
    assert entered.wait(20)
    gate.set()
    first.join(20)
    assert not first.is_alive()
    assert calls(db, task_id) == [("verify", "ok", None)]
    assert state(db, task_id)[:2] == ("generating", "verify") and state(db, task_id)[4] == version
    assert db.execute("SELECT count(*) FROM qa.verifications WHERE task_id = %s", (task_id,)).fetchone() == (0,)
    release.set()
    second.join(20)
    assert not second.is_alive()
    monkeypatch.setattr(generator.files, "check_file", real)
    assert (box["task"].status, box["task"].step, box["task"].reason) == ("failed", "verify", "result_not_saved")
    assert len(model.requests) == 1 and calls(db, task_id) == [("verify", "ok", None)]
    assert db.execute("SELECT count(*) FROM qa.verifications WHERE task_id = %s", (task_id,)).fetchone() == (0,)
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "retry", "expected_version": box["task"].version, "idempotency_key": secrets.token_hex(8)})
    final = run(e2e, task_id, model)
    assert (final.status, final.step) == ("generating", "start")
    assert len(model.requests) == 2
    assert db.execute("""
        SELECT task_version, state FROM qa.model_calls WHERE task_id = %s ORDER BY id
    """, (task_id,)).fetchall() == [(version, "ok"), (box["task"].version + 1, "ok")]
    assert db.execute("SELECT count(*) FROM qa.verifications WHERE task_id = %s", (task_id,)).fetchone() == (1,)


def test_retry_does_not_fall_back_to_older_research(user, db, e2e):
    plain = [op("open"), op("value", MESSAGE, expected="", criterion="c1"),
             op("fill", MESSAGE, value="Черновик QA-3.6"), op("value", MESSAGE, expected="Черновик QA-3.6", criterion="c1"),
             op("reload"), op("value", MESSAGE, expected="Черновик QA-3.6", criterion="c1")]
    extended = [*plain[:4], op("visible", {"role": "button", "name": "Отправить"}, criterion="c1"), *plain[4:]]
    task_id = make_task(db, user, "draft", plain, test_sha=e2e["sha"])
    older = db.execute("SELECT id FROM qa.researches WHERE task_id = %s", (task_id,)).fetchone()[0]
    newer = add_research(db, task_id, extended, {})
    model = Model(REJECT, ACCEPT)
    task = run(e2e, task_id, model)
    assert task.reason == "test_rejected" and len(model.requests) == 1
    assert db.execute("SELECT research_id FROM qa.tests WHERE id = %s", (task.test_id,)).fetchone() == (newer,)
    rejected_sha = stored(db, task.test_id)[5]
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "retry", "expected_version": task.version, "idempotency_key": secrets.token_hex(8)})
    waiting = run(e2e, task_id, model)
    assert (waiting.status, waiting.step, waiting.test_id) == ("generating", "research", None)
    assert len(model.requests) == 1
    assert db.execute("SELECT count(*) FROM qa.tests WHERE task_id = %s", (task_id,)).fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM qa.tests WHERE research_id = %s", (older,)).fetchone() == (0,)
    same = add_research(db, task_id, extended, {})
    again = run(e2e, task_id, model)
    assert again.reason == "test_rejected" and len(model.requests) == 1
    assert stored(db, again.test_id)[5] == rejected_sha
    user.request("POST", f"/api/tasks/{task_id}/decisions", {
        "action": "retry", "expected_version": again.version, "idempotency_key": secrets.token_hex(8)})
    changed = add_research(db, task_id, plain, {})
    final = run(e2e, task_id, model)
    assert (final.status, final.step) == ("generating", "start") and len(model.requests) == 2
    assert stored(db, final.test_id)[5] != rejected_sha
    used = db.execute("SELECT research_id FROM qa.tests WHERE task_id = %s ORDER BY created_at", (task_id,)).fetchall()
    assert [row[0] for row in used] == [newer, same, changed]
