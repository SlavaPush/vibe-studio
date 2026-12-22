import json
import secrets

import pytest
from psycopg.types.json import Jsonb

from access.tests import test_registry as registry
from apps.qa.changes.reader import ChangesError
from apps.qa.runner import generate as files
from apps.qa.runner import protocol
from app import generator, model_calls, queries
from test_flow import advance, flow_repos, nullable
from test_generation import Model, add_research, calls, op
from test_planning import MODEL_QUESTION, QUESTION, create, decide, planning, repos, settled, stand, task_of, wait_for

MODEL = {"role": "combobox", "name": "Модель"}
HAIKU = "Claude Haiku 5.5"
GENERAL = "Выбранная модель должна сохраниться после обновления вкладки. Проверка QA-4.6."
NAMED = ("После выбора модели «Claude Haiku 5.5» и обновления вкладки в списке «Модель» должна остаться выбранной "
         "«Claude Haiku 5.5». Исходное значение списка «Авто». Проверка QA-4.6.")
EXACT = ("Выбери в списке «Модель» пункт «Claude Haiku 5.5» и обнови вкладку. После обновления текст списка «Модель» "
         "должен быть «Claude Haiku 5.5». Исходный текст списка «Авто». Проверка QA-4.6.")
TEXTS = {1: GENERAL, 2: GENERAL, 3: NAMED, 4: NAMED.replace("QA-4.6.", "QA-4.6, попытка 2."), 5: NAMED, 6: EXACT}
LIVE_SHA = "51ae144c024fff66367724a23139a862f2901f1d5a7e628390190231d6cba746"


def criterion(cid, source, requirement, precondition, action, expected, scope):
    return {"id": cid, "source": source, "requirement": requirement, "precondition": precondition, "action": action,
            "expected": expected, "scope": scope}


CRITERIA = {
    1: criterion("model-reload-persist", "text", "Выбранная модель сохраняется после обновления вкладки",
                 "Тестовый пользователь создан исполнителем и вошёл в чат. В GET /api/models есть текстовая модель с "
                 "selectable = true",
                 "Выбрать в списке «Модель» текстовую модель, отличную от «Авто», и перезагрузить ту же вкладку",
                 "После восстановления сеанса и загрузки каталога в списке «Модель» выбрана та же текстовая модель",
                 "Выбор модели после обновления вкладки"),
    2: criterion("model-reload-keeps-selection", "catalog",
                 "Выбранная текстовая модель сохраняется после обновления вкладки (QA-4.6)",
                 "Тестовый пользователь создан исполнителем и вошёл в чат. В GET /api/models есть текстовая модель с "
                 "selectable = true, отличная от «Авто»",
                 "В выборе «Модель» выбрать текстовую модель, отличную от «Авто», и перезагрузить ту же вкладку",
                 "После восстановления сеанса и загрузки каталога моделей в выборе «Модель» выбрана та же текстовая "
                 "модель", "Выбранная модель после обновления вкладки"),
    3: criterion("model-reload-haiku", "text",
                 "После выбора модели «Claude Haiku 5.5» и обновления вкладки в списке «Модель» остаётся выбранной "
                 "«Claude Haiku 5.5»",
                 "Тестовый пользователь выполнил вход, в списке «Модель» выбрано исходное значение «Авто», в каталоге "
                 "моделей есть «Claude Haiku 5.5»", "Выбрать в списке «Модель» пункт «Claude Haiku 5.5» и обновить вкладку",
                 "После восстановления сеанса и загрузки каталога в списке «Модель» выбрана «Claude Haiku 5.5»",
                 "Выбор модели в списке «Модель» после обновления вкладки"),
    4: criterion("model-reload-haiku", "text",
                 "После выбора модели «Claude Haiku 5.5» и обновления вкладки в списке «Модель» остаётся выбранной "
                 "«Claude Haiku 5.5»",
                 "Тестовый пользователь создан исполнителем и вошёл в чат. В списке «Модель» выбрано исходное значение "
                 "«Авто». В GET /api/models есть текстовая модель «Claude Haiku 5.5» с selectable = true",
                 "Выбрать в списке «Модель» пункт «Claude Haiku 5.5» и обновить ту же вкладку",
                 "После восстановления сеанса и загрузки каталога в списке «Модель» выбрана «Claude Haiku 5.5»",
                 "Выбор модели после обновления вкладки"),
    5: criterion("model-reload-haiku", "text",
                 "После выбора модели «Claude Haiku 5.5» и обновления вкладки в списке «Модель» остаётся выбранной "
                 "«Claude Haiku 5.5»",
                 "Тестовый пользователь создан исполнителем и вошёл в чат. Исходное значение списка «Модель» — «Авто». "
                 "В списке доступна модель «Claude Haiku 5.5»",
                 "Выбрать в списке «Модель» значение «Claude Haiku 5.5» и обновить вкладку",
                 "После восстановления сеанса и загрузки каталога в списке «Модель» выбрана «Claude Haiku 5.5»",
                 "Выбранная текстовая модель после обновления вкладки"),
    6: criterion("model-reload-haiku", "text", "Выбранная модель «Claude Haiku 5.5» сохраняется после обновления вкладки",
                 "Тестовый пользователь вошёл в чат, в списке «Модель» выбрано «Авто», в списке есть пункт "
                 "«Claude Haiku 5.5»", "Выбрать в списке «Модель» пункт «Claude Haiku 5.5» и обновить вкладку",
                 "После обновления вкладки текст списка «Модель» равен «Claude Haiku 5.5»", "Список «Модель», та же вкладка"),
    7: criterion("model-persists-reload", "text", "Выбранная модель сохраняется после обновления вкладки.",
                 "Тестовый пользователь вошёл в чат",
                 "Выбрать в списке «Модель» текстовую модель с подписью model_label и перезагрузить ту же вкладку.",
                 "После восстановления сеанса и загрузки каталога в списке «Модель» выбрана модель с подписью "
                 "model_label.", "Список «Модель», та же вкладка"),
    8: criterion("model-reload-haiku", "answer", "Выбранная модель сохраняется после обновления вкладки",
                 "Тестовый пользователь вошёл в чат",
                 "В списке «Модель» выбрать «Claude Haiku 5.5» и обновить ту же вкладку",
                 "После восстановления сеанса и загрузки каталога в списке «Модель» выбрана «Claude Haiku 5.5»",
                 "Список «Модель», та же вкладка"),
    9: criterion("model-reload-persist", "answer", "Выбранная текстовая модель сохраняется после обновления вкладки",
                 "Тестовый пользователь создан исполнителем и вошёл в чат.",
                 "В выборе «Модель» выбрать «Claude Haiku 5.5» и перезагрузить ту же вкладку",
                 "После восстановления сеанса и загрузки каталога в выборе «Модель» выбрана «Claude Haiku 5.5»",
                 "Только выбор модели после обновления вкладки"),
}
TEXTS[7] = TEXTS[8] = TEXTS[9] = GENERAL
LIVE_DATA = {"model_label": HAIKU}
LIVE_ANSWER = json.loads(
    '{"operations": [{"action": "open", "target": null, "value": null, "option": null, "key": null, "expected": null, '
    '"criterion": null}, {"action": "text", "target": {"role": "combobox", "name": "Модель", "scope": []}, "value": '
    'null, "option": null, "key": null, "expected": "Авто", "criterion": "model-reload-haiku"}, {"action": "select", '
    '"target": {"role": "combobox", "name": "Модель", "scope": []}, "value": null, "option": "Claude Haiku 5.5", "key": '
    'null, "expected": null, "criterion": null}, {"action": "text", "target": {"role": "combobox", "name": "Модель", '
    '"scope": []}, "value": null, "option": null, "key": null, "expected": "Claude Haiku 5.5", "criterion": '
    '"model-reload-haiku"}, {"action": "reload", "target": null, "value": null, "option": null, "key": null, '
    '"expected": null, "criterion": null}, {"action": "text", "target": {"role": "combobox", "name": "Модель", "scope": '
    '[]}, "value": null, "option": null, "key": null, "expected": "Claude Haiku 5.5", "criterion": '
    '"model-reload-haiku"}]}')
NOT_IN_PLAN = "операция 2 отклонена: not_in_plan: expected «Авто» нет в data плана"
DATA = {"model_label": HAIKU, "initial_model_label": "Авто"}
CID = "model-reload-haiku"


def checked(action, expected):
    return op(action, MODEL, expected=expected, criterion=CID)


STEPS = [op("open"), checked("text", "Авто"), op("select", MODEL, option=HAIKU), checked("text", HAIKU), op("reload"),
         checked("text", HAIKU)]
TRACE = [op("open"), checked("value", "Авто"), op("select", MODEL, option=HAIKU), checked("value", HAIKU), op("reload"),
         checked("value", HAIKU)]
GENERAL_FIRST = [op("open"), op("visible", MODEL, criterion="model-reload-keeps-selection"),
                 op("optionsEqualCatalog", MODEL, criterion="model-reload-keeps-selection")]
GENERAL_EXECUTED = [*GENERAL_FIRST[:2], op("open"), op("click", MODEL),
                    op("optionsEqualCatalog", MODEL, criterion="model-reload-keeps-selection")]
INVALID_ROLE = "операции 2, 4, 6 отклонены: invalid_role: value допускает роль target textbox, получена combobox"
EXTRA_FIELD = "лишнее поле criterion в операции select"
NOT_CHECKED = "последовательность не проверяет критерий (not_checked_before_reload): шаг 4: значение не проверено до reload"
ACCEPT = {"accepted": True, "reason": "Тест проверяет выбранную модель до и после обновления вкладки.",
          "criteria": [{"id": CID, "checked": True, "reason": "Значение проверено после reload."}]}


def answer(steps):
    return {"operations": [nullable(item) for item in steps]}


def plan_answer(number, scenario="model-reload", data=None, author=(), item=None):
    return {"kind": "plan", "question": None, "options": [], "scenario_id": scenario,
            "criteria": [(item or CRITERIA[number]) | {"author_data": list(author)}],
            "data": [{"name": key, "value": value} for key, value in (data or {}).items()], "additions": []}


def value_question(number):
    return f"Какое точное значение использовать в действии «{CRITERIA[number]['action']}»?"


def research_task(db, user, repos, number, data):
    task_id = "tsk_" + secrets.token_hex(16)
    target = registry.run("qa_runner", """
        SELECT to_jsonb(c) FROM (SELECT environment, version_no, commit_sha, base_sha, release_ref
                                 FROM environments.current() WHERE environment = 'demo-a') c
    """)[0][0]
    seq = registry.run("qa_runner", """
        SELECT s.suspension_seq FROM qa.profiles p, access.account_status(p.account_id) s WHERE p.id = %s
    """, (user.me["id"],))[0][0]
    checks = [{"scenario_id": "smoke", "selection": "required", "reason": "Обязательный минимум.", "has_test": True},
              {"scenario_id": "model-reload", "selection": "required", "reason": "Сценарий задачи.", "has_test": False}]
    with db.transaction():
        db.execute("""
            INSERT INTO qa.tasks (id, author_id, author_name, suspension_seq, kind, text, target, mode, status, step,
                                  plan_version)
            VALUES (%s, %s, %s, %s, 'text', %s, %s, 'mock', 'generating', 'research', 1)
        """, (task_id, user.me["id"], user.me["display_name"], seq, TEXTS[number], Jsonb(target)))
        db.execute("""
            INSERT INTO qa.plans (task_id, version, status, approved_by, approved_at, target, test_sha, rules_sha,
                                  diff_known, criteria, checks, data)
            VALUES (%s, 1, 'approved', %s, now(), %s, %s, %s, true, %s, %s, %s)
        """, (task_id, Jsonb({"id": user.me["id"], "display_name": user.me["display_name"]}), Jsonb(target),
              repos["sha"], "e" * 40, Jsonb([CRITERIA[number]]), Jsonb(checks), Jsonb(data)))
    return task_id


def details(db, task_id):
    return db.execute("SELECT purpose, state, reason, detail FROM qa.model_calls WHERE task_id = %s ORDER BY id",
                      (task_id,)).fetchall()


def model_rows(db):
    return db.execute("SELECT count(*) FROM qa.model_calls").fetchone()[0]


@pytest.mark.parametrize("number,scenario", [(1, None), (2, "model-reload")])
def test_general_text_asks_for_model_instead_of_empty_plan(user, db, repos, stand, number, scenario):
    rules = [{"match": HAIKU, "answers": [{"answer": plan_answer(6, scenario, DATA, ["model_label"])}]},
             {"match": "выбранная модель должна сохраниться",
              "answers": [{"answer": plan_answer(number, scenario, author=["model_label"])}]}]
    with planning(repos, rules):
        task = wait_for(task_of(user, create(user, TEXTS[number], stand["version"])["id"]), settled)
        assert (task["status"], task["plan_version"], task["question"]) == ("needs_input", None, value_question(number))
        assert task["question"].count("?") == 1 and "«Модель»" in task["question"]
        decide(user, task, "answer", text=HAIKU)
        answered = wait_for(task_of(user, task["id"]), settled)
    assert (answered["status"], answered["question"]) == ("awaiting_approval", None)
    plan, = user.request("GET", f"/api/tasks/{task['id']}/plans")
    assert plan["data"] == DATA and plan["criteria"] == [CRITERIA[6]]
    stored = db.execute("SELECT criteria FROM qa.plans WHERE task_id = %s", (task["id"],)).fetchone()[0]
    assert stored == [CRITERIA[6]]
    assert [row[:3] for row in details(db, task["id"])] == [("plan", "ok", None)] * 2


def run_plan(user, repos, stand, text, *answers):
    rules = [{"match": text, "answers": [{"answer": item} for item in answers]}]
    with planning(repos, rules):
        return wait_for(task_of(user, create(user, text, stand["version"])["id"]), settled)


THEME = criterion("theme", "text", "Тёмная тема остаётся включённой после обновления вкладки", "Выполнен вход",
                  "Выбрать тёмную тему и обновить вкладку", "Тёмная тема выбрана", "Та же вкладка")


def test_theme_choice_without_author_value_gets_plan(user, db, repos, stand):
    task = run_plan(user, repos, stand, "Выбери тёмную тему и обнови вкладку", plan_answer(0, None, item=THEME))
    assert (task["status"], task["question"]) == ("awaiting_approval", None)
    plan, = user.request("GET", f"/api/tasks/{task['id']}/plans")
    assert plan["criteria"] == [THEME] and plan["data"] == {}


@pytest.mark.parametrize("data", [{"initial_model_label": "Авто"}, {"model_label": "Claude Sonnet 5.5"}])
def test_missing_or_invented_author_value_gets_question(user, db, repos, stand, data):
    task = run_plan(user, repos, stand, GENERAL, plan_answer(2, data=data, author=["model_label"]))
    assert (task["status"], task["plan_version"], task["question"]) == ("needs_input", None, value_question(2))


def test_answer_without_author_data_is_rejected_after_retry(user, db, repos, stand):
    old = plan_answer(6, data=DATA)
    old["criteria"] = [CRITERIA[6]]
    task = run_plan(user, repos, stand, EXACT, old)
    assert (task["status"], task["reason"]) == ("failed", "invalid_response")
    assert details(db, task["id"]) == [
        ("plan", "failed", "invalid_response", "invalid_response: ответ не прошёл проверку схемы или безопасности")] * 2


def test_wrong_author_key_name_is_rejected(user, db, repos, stand):
    task = run_plan(user, repos, stand, EXACT, plan_answer(6, data=DATA, author=["Model Label"]),
                    plan_answer(6, data=DATA, author=["model_label"]))
    assert task["status"] == "awaiting_approval"
    assert [row[2:] for row in details(db, task["id"])] == [
        ("invalid_response", "invalid_response: неверные имена author_data"), (None, None)]


@pytest.mark.parametrize("reply", ["guess", "question"])
def test_ambiguous_model_task_gets_one_question(user, db, repos, stand, reply):
    guess = plan_answer(2)
    rules = [{"match": "сохранение модели", "answers": [{"answer": guess if reply == "guess" else QUESTION}]}]
    with planning(repos, rules):
        task = wait_for(task_of(user, create(user, "Проверь сохранение модели", stand["version"])["id"]), settled)
    assert (task["status"], task["plan_version"]) == ("needs_input", None)
    assert task["question"].count("?") == 1
    if reply == "guess":
        assert task["question"] == MODEL_QUESTION
    assert user.request("GET", f"/api/tasks/{task['id']}/plans") == []


def test_exact_text_gives_plan_with_data(user, db, repos, stand):
    task = run_plan(user, repos, stand, EXACT, plan_answer(6, data=DATA, author=["model_label"]))
    assert (task["status"], task["question"]) == ("awaiting_approval", None)
    plan, = user.request("GET", f"/api/tasks/{task['id']}/plans")
    assert plan["criteria"] == [CRITERIA[6]] and plan["data"] == DATA and "author_data" not in json.dumps(plan)


@pytest.mark.parametrize("number", [1, 2])
def test_empty_plan_research_without_key_action_is_rejected(user, db, flow_repos, number):
    first = [GENERAL_FIRST[0], *(item | {"criterion": CRITERIA[number]["id"]} for item in GENERAL_FIRST[1:])]
    task_id = research_task(db, user, flow_repos, number, {})
    model = Model(answer(first), answer(first))
    assert advance(flow_repos, task_id, model)[:3] == ("failed", "research", "invalid_response")
    rows = details(db, task_id)
    assert [row[:3] for row in rows] == [("research", "failed", "invalid_response")] * 2
    assert all(row[3].startswith("invalid_response: последовательность не проверяет критерий (") for row in rows)
    assert db.execute("SELECT count(*) FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone() == (0,)


def test_executed_research_with_second_open_keeps_generator_reason(user, db, flow_repos):
    task_id = research_task(db, user, flow_repos, 2, {})
    db.execute("UPDATE qa.tasks SET step = 'generate' WHERE id = %s", (task_id,))
    research_id = add_research(db, task_id, GENERAL_EXECUTED, {})
    assert advance(flow_repos, task_id)[:3] == ("failed", "generate", "generation_failed")
    assert db.execute("SELECT rejection FROM qa.researches WHERE id = %s", (research_id,)).fetchone() == (
        "invalid_steps: открыть чат можно только первым шагом",)


@pytest.mark.parametrize("number", [3, 4, 5])
def test_value_on_combobox_is_rejected_with_saved_reason(user, db, flow_repos, number):
    task_id = research_task(db, user, flow_repos, number, DATA)
    model = Model(answer(TRACE), answer(TRACE))
    assert advance(flow_repos, task_id, model)[:3] == ("failed", "research", "invalid_response")
    first, second = model.requests
    assert ("value: значение поля ввода равно expected из data. Поля: target, expected, criterion. Роль target: "
            "textbox.") in first["data"]["operations"]
    assert f"Предыдущий ответ отклонён (invalid_response: {INVALID_ROLE})" in second["instructions"]
    assert details(db, task_id) == [("research", "failed", "invalid_response", "invalid_response: " + INVALID_ROLE)] * 2
    stored = " ".join(row[3] for row in details(db, task_id))
    for text in (generator.RESEARCH_PROMPT.splitlines()[0], *generator.OPERATIONS, TEXTS[number], user.me["id"]):
        assert text not in stored


def generated(db, user, flow_repos, task_id, model):
    assert advance(flow_repos, task_id, model)[:2] == ("generating", "research")
    assert db.execute("SELECT operations FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone() == (STEPS,)
    add_research(db, task_id, STEPS, {6: "Авто"})
    assert advance(flow_repos, task_id, Model(ACCEPT))[:2] == ("ready", None)
    task = user.request("GET", f"/api/tasks/{task_id}")
    return task, db.execute("SELECT status, file_sha256 FROM qa.tests WHERE id = %s", (task["test_id"],)).fetchone()


@pytest.mark.parametrize("number", [3, 4, 5])
def test_answer_corrected_after_saved_reason_gives_test(user, db, flow_repos, number):
    task_id = research_task(db, user, flow_repos, number, DATA)
    task, test = generated(db, user, flow_repos, task_id, Model(answer(TRACE), answer(STEPS)))
    assert test[0] == "verified"
    assert calls(db, task_id) == [
        ("research", "failed", "invalid_response"), ("research", "ok", None), ("verify", "ok", None)]
    run = user.request("GET", f"/api/runs/{task['first_run_id']}")
    user.request("POST", f"/api/runs/{run['id']}/cancel", {
        "expected_version": run["version"], "idempotency_key": secrets.token_hex(8)})


def recheck(cid, extra=False):
    select = op("select", MODEL, option=HAIKU, **({"criterion": cid} if extra else {}))
    return [op("open"), select, op("reload"), op("text", MODEL, expected=HAIKU, criterion=cid)]


def test_recheck_answers_name_every_violation_in_one_retry(user, db, flow_repos):
    task_id = research_task(db, user, flow_repos, 7, {"model_label": HAIKU})
    model = Model(answer(recheck("model-persists-reload", True)), answer(recheck("model-persists-reload")))
    assert advance(flow_repos, task_id, model)[:3] == ("failed", "research", "invalid_response")
    assert len(model.requests) == 2
    assert details(db, task_id) == [
        ("research", "failed", "invalid_response", f"invalid_response: {EXTRA_FIELD}; {NOT_CHECKED}"),
        ("research", "failed", "invalid_response", f"invalid_response: {NOT_CHECKED}")]
    assert f"Предыдущий ответ отклонён (invalid_response: {EXTRA_FIELD}; {NOT_CHECKED})" in model.requests[1]["instructions"]


def test_extra_fields_and_sequence_are_named_together(user, db, flow_repos):
    task_id = research_task(db, user, flow_repos, 3, DATA)
    both = [op("open"), op("select", MODEL, option=HAIKU, criterion=CID), checked("text", HAIKU) | {"option": HAIKU}]
    model = Model(answer(both), answer(both))
    assert advance(flow_repos, task_id, model)[:3] == ("failed", "research", "invalid_response")
    reason = ("лишнее поле criterion в операции select; лишнее поле option в операции text; последовательность не "
              "проверяет критерий (reload_missing): для сохранения состояния нужен reload после установки значения")
    assert details(db, task_id)[0] == ("research", "failed", "invalid_response", "invalid_response: " + reason)
    assert f"Предыдущий ответ отклонён (invalid_response: {reason})" in model.requests[1]["instructions"]


def test_recheck_answer_corrected_after_retry_gives_test(user, db, flow_repos):
    task_id = research_task(db, user, flow_repos, 3, DATA)
    model = Model(answer(recheck(CID, True)), answer(STEPS))
    task, test = generated(db, user, flow_repos, task_id, model)
    assert test[0] == "verified"
    assert calls(db, task_id) == [
        ("research", "failed", "invalid_response"), ("research", "ok", None), ("verify", "ok", None)]
    assert f"(invalid_response: {EXTRA_FIELD}; {NOT_CHECKED})" in model.requests[1]["instructions"]
    run = user.request("GET", f"/api/runs/{task['first_run_id']}")
    user.request("POST", f"/api/runs/{run['id']}/cancel", {
        "expected_version": run["version"], "idempotency_key": secrets.token_hex(8)})


def test_exact_task_gives_live_test_and_replay_without_model(user, db, flow_repos):
    task_id = research_task(db, user, flow_repos, 6, DATA)
    task, test = generated(db, user, flow_repos, task_id, Model(answer(STEPS)))
    assert test == ("verified", LIVE_SHA)
    assert calls(db, task_id) == [("research", "ok", None), ("verify", "ok", None)]
    before = model_rows(db)
    run = user.request("GET", f"/api/runs/{task['first_run_id']}")
    run = user.request("POST", f"/api/runs/{run['id']}/cancel", {
        "expected_version": run["version"], "idempotency_key": secrets.token_hex(8)})
    stage = registry.run("qa_runner", "SELECT version_no FROM environments.current() WHERE environment = 'stage'")[0][0]
    replay = user.request("POST", f"/api/runs/{run['id']}/repeat", {
        "environment": "stage", "version_no": stage, "expected_version": run["version"],
        "idempotency_key": secrets.token_hex(8)}, status=201)
    assert replay["source_run_id"] == run["id"] and replay["target"]["environment"] == "stage"
    assert (replay["file_sha256"], replay["test_id"], replay["plan_version"]) == (LIVE_SHA, task["test_id"], 1)
    assert model_rows(db) == before
    user.request("POST", f"/api/runs/{replay['id']}/cancel", {
        "expected_version": replay["version"], "idempotency_key": secrets.token_hex(8)})


def running_clarification(db, task_id, index, number=1):
    research_id = "rsh_" + secrets.token_hex(12)
    db.execute("""
        INSERT INTO qa.researches (id, task_id, plan_version, environment, target, status, proposal_id)
        SELECT %s, id, plan_version, 'demo-a', target, 'running', (SELECT id FROM qa.proposals WHERE task_id = %s)
        FROM qa.tasks WHERE id = %s
    """, (research_id, task_id, task_id))
    request = {"index": index, "operation": STEPS[index - 1], "reason": "ambiguous", "candidates": [], "elements": [],
               "number": number}
    db.execute("INSERT INTO qa.clarifications (research_id, number, request) VALUES (%s, %s, %s)",
               (research_id, number, Jsonb(request)))
    return research_id


def close(db, task_id, research_id):
    db.execute("UPDATE qa.researches SET status = 'cancelled', finished_at = now(), lease_until = NULL WHERE id = %s",
               (research_id,))
    db.execute("UPDATE qa.tasks SET status = 'cancelled' WHERE id = %s", (task_id,))


def test_clarification_does_not_repeat_open(user, db, flow_repos):
    task_id = research_task(db, user, flow_repos, 6, DATA)
    restarted, replacement = answer(STEPS), answer(STEPS[2:])
    model = Model(answer(STEPS), restarted, replacement)
    advance(flow_repos, task_id, model)
    research_id = running_clarification(db, task_id, 3)
    assert advance(flow_repos, task_id, model)[:2] == ("generating", "research")
    row = db.execute("SELECT status, operations FROM qa.clarifications WHERE research_id = %s",
                     (research_id,)).fetchone()
    assert row == ("answered", STEPS[2:])
    rows = details(db, task_id)
    assert [item[:3] for item in rows] == [("research", "ok", None), ("research", "failed", "invalid_response"),
                                           ("research", "ok", None)]
    assert rows[1][3] == ("invalid_response: open допускается только первым шагом, ответ на уточнение не повторяет "
                          "open и выполненные операции")
    assert model.requests[1]["data"]["clarification"]["index"] == 3
    close(db, task_id, research_id)


def test_second_clarification_counts_executed_operations(user, db, flow_repos):
    task_id = research_task(db, user, flow_repos, 6, DATA)
    model = Model(answer(STEPS), answer(STEPS[2:]), answer(STEPS[3:]))
    advance(flow_repos, task_id, model)
    research_id = running_clarification(db, task_id, 3)
    advance(flow_repos, task_id, model)
    db.execute("INSERT INTO qa.clarifications (research_id, number, request) VALUES (%s, 2, %s)", (research_id, Jsonb({
        "index": 5, "operation": STEPS[3], "reason": "ambiguous", "candidates": [], "elements": [], "number": 2})))
    assert advance(flow_repos, task_id, model)[:2] == ("generating", "research")
    assert db.execute("SELECT status, operations FROM qa.clarifications WHERE research_id = %s AND number = 2",
                      (research_id,)).fetchone() == ("answered", STEPS[3:])
    close(db, task_id, research_id)


def test_operation_list_follows_protocol_roles():
    assert set(generator.DESCRIPTIONS) == set(protocol.ACTIONS)
    for action, (_, roles) in protocol.ACTIONS.items():
        line, = [item for item in generator.OPERATIONS if item.startswith(action + ":")]
        if roles:
            assert line.endswith(f" Роль target: {', '.join(roles)}.")
    assert "combobox" not in protocol.ACTIONS["value"][1] and "combobox" in protocol.ACTIONS["text"][1]


def test_operation_list_follows_protocol_fields():
    assert set(generator.FIELDS) == set(generator.OPERATION["properties"]) - {"action"}
    for action, (fields, _) in protocol.ACTIONS.items():
        line, = [item for item in generator.OPERATIONS if item.startswith(action + ":")]
        assert f" Поля: {', '.join(fields) or 'нет'}." in line
        assert ("criterion" in fields) == (action in protocol.ASSERTIONS)
    rule, = [item for item in generator.OPERATIONS if item.startswith("Утверждения:")]
    assert rule.startswith(f"Утверждения: {', '.join(protocol.ASSERTIONS)}.")
    assert all(action in rule for action in protocol.ACTIONS)


def test_persist_rule_uses_validator_words():
    rule, = [item for item in generator.OPERATIONS if item.startswith("Сохранение состояния")]
    for words in ("исходное значение до изменения", "значение до reload", "установленное значение после reload",
                  "После reload значение не устанавливается заново"):
        assert words in rule
    order = [rule.index(words) for words in ("исходное значение", "изменить", "значение до reload", ", reload,",
                                             "после reload")]
    assert order == sorted(order)


def test_initial_check_rule_does_not_contradict_data_rule():
    rule, = [item for item in generator.OPERATIONS if item.startswith("Сохранение состояния")]
    assert "если исходное значение есть в data, проверить исходное значение до изменения, иначе не добавлять эту " \
           "проверку" in rule
    assert "проверить исходное значение до изменения, изменить" not in rule
    assert "expected для text и value бери только из data" in generator.RESEARCH_PROMPT


def check_of(number, data=DATA):
    plan = {"criteria": [CRITERIA[number]], "data": data, "checks": [
        {"scenario_id": "model-reload", "selection": "required", "reason": "Сценарий задачи.", "has_test": False}]}
    return generator.operations_check(plan, "tsk_" + "0" * 32)[1]


def test_several_violations_are_masked_per_part():
    forged = [op("open"), op("select", MODEL, option=HAIKU, criterion=CID),
              op("value", {"role": "owner@example.com", "name": "Модель"}, expected="Авто", criterion=CID)]
    with pytest.raises(ChangesError) as error:
        check_of(3)(answer(forged))
    text = model_calls.rejection("invalid_response", str(error.value))
    assert text == f"invalid_response: {EXTRA_FIELD}; {queries.REDACTED}"
    assert "owner@example.com" not in text


def test_several_violations_keep_detail_limit():
    noisy = {"value": HAIKU, "option": HAIKU, "key": "Enter", "expected": HAIKU, "criterion": CID}
    steps = [op("open"), op("click", MODEL, **noisy), op("reload", **noisy)]
    with pytest.raises(ChangesError) as error:
        check_of(3)(answer(steps))
    assert str(error.value).count("лишнее поле") == 10
    text = model_calls.rejection("invalid_response", str(error.value))
    assert len(text) == model_calls.DETAIL_LIMIT and text.endswith("…")


@pytest.mark.parametrize("index,item,reason", [
    (3, op("select", MODEL, option="Claude Sonnet 5.5"), "option «Claude Sonnet 5.5» нет в data плана"),
    (4, checked("text", "Claude Sonnet 5.5"), "expected «Claude Sonnet 5.5» нет в data плана"),
])
def test_value_outside_plan_is_still_rejected_with_field(index, item, reason):
    steps = [*STEPS]
    steps[index - 1] = item
    with pytest.raises(ChangesError) as error:
        check_of(3)(answer(steps))
    assert str(error.value) == f"операция {index} отклонена: not_in_plan: {reason}"


def test_unsafe_value_outside_plan_is_masked():
    steps = [*STEPS]
    steps[1] = checked("text", "owner@example.com")
    with pytest.raises(ChangesError) as error:
        check_of(3)(answer(steps))
    assert str(error.value) == queries.REDACTED


def test_live_answer_without_initial_value_names_field_in_retry(user, db, flow_repos):
    task_id = research_task(db, user, flow_repos, 8, LIVE_DATA)
    model = Model(LIVE_ANSWER, LIVE_ANSWER)
    assert advance(flow_repos, task_id, model)[:3] == ("failed", "research", "invalid_response")
    assert details(db, task_id) == [("research", "failed", "invalid_response", "invalid_response: " + NOT_IN_PLAN)] * 2
    assert f"Предыдущий ответ отклонён (invalid_response: {NOT_IN_PLAN})" in model.requests[1]["instructions"]


def test_answer_without_initial_check_gives_test(user, db, flow_repos):
    task_id = research_task(db, user, flow_repos, 8, LIVE_DATA)
    steps = [STEPS[0], *STEPS[2:]]
    assert advance(flow_repos, task_id, Model(answer(steps)))[:2] == ("generating", "research")
    assert db.execute("SELECT operations FROM qa.proposals WHERE task_id = %s", (task_id,)).fetchone() == (steps,)
    add_research(db, task_id, steps, {})
    assert advance(flow_repos, task_id, Model(ACCEPT))[:2] == ("ready", None)
    task = user.request("GET", f"/api/tasks/{task_id}")
    assert db.execute("SELECT status FROM qa.tests WHERE id = %s", (task["test_id"],)).fetchone() == ("verified",)
    run = user.request("GET", f"/api/runs/{task['first_run_id']}")
    user.request("POST", f"/api/runs/{run['id']}/cancel", {
        "expected_version": run["version"], "idempotency_key": secrets.token_hex(8)})


@pytest.mark.parametrize("message", [
    "получена sk-" + "a" * 24, "получена user@example.com", "получена test-0123456789abcdef",
    "путь /Users/owner/project", "ключ Bearer " + "b" * 20,
])
def test_saved_reason_is_masked(message):
    assert model_calls.rejection("invalid_response", message) == "invalid_response: " + queries.REDACTED


def test_saved_reason_is_short_and_plain():
    assert model_calls.rejection("invalid_response", None) is None
    text = model_calls.rejection("invalid_response", "строка\nс\x00управляющими " + "я" * 400)
    assert len(text) == model_calls.DETAIL_LIMIT and text.endswith("…") and "\n" not in text and "\x00" not in text


def test_unsafe_role_in_answer_is_not_stored(user, db, flow_repos):
    task_id = research_task(db, user, flow_repos, 6, DATA)
    forged = [*STEPS[:1], op("value", {"role": "owner@example.com", "name": "Модель"}, expected="Авто", criterion=CID)]
    model = Model(answer(forged), answer(forged))
    assert advance(flow_repos, task_id, model)[:3] == ("failed", "research", "invalid_response")
    assert {row[3] for row in details(db, task_id)} == {"invalid_response: " + queries.REDACTED}
    assert "owner@example.com" not in model.requests[1]["instructions"]


PERSIST_ID = "model-reload-persist"
PERSIST_STEPS = [op("open"), op("select", MODEL, option=HAIKU), op("text", MODEL, expected=HAIKU, criterion=PERSIST_ID),
                 op("reload"), op("text", MODEL, expected=HAIKU, criterion=PERSIST_ID)]
PERSIST_SHA = "a68522f1e3bc7244d4166c3d0197f9b3b513abb054562fb644a2a2810baf73f7"
PERSIST_PLAN = {"criteria": [CRITERIA[9]], "data": LIVE_DATA, "checks": []}


def test_methods_follow_protocol_and_research_rules():
    assert set(files.METHODS) == set(protocol.ACTIONS) == set(generator.DESCRIPTIONS)
    for action, (method, arguments) in files.METHODS.items():
        line, = [item for item in generator.METHODS if item.startswith(f"chat.{method}(")]
        assert f"операция {action}, {generator.DESCRIPTIONS[action]}" in line
        research, = [item for item in generator.OPERATIONS if item.startswith(action + ":")]
        assert generator.DESCRIPTIONS[action] in research
        allowed = protocol.ACTIONS[action][1]
        assert line.endswith(f" Роль target: {', '.join(allowed)}." if allowed else generator.DESCRIPTIONS[action])
        assert ("id утверждения a<номер шага>" in line) == ("assertion" in arguments)
    for rule in generator.SHARED_RULES:
        assert rule in generator.METHODS and rule in generator.OPERATIONS
    text, = [item for item in generator.METHODS if item.startswith("chat.expectText(")]
    value, = [item for item in generator.METHODS if item.startswith("chat.expectValue(")]
    assert "combobox" in text and "подпись выбранного пункта" in text and "combobox" not in value


def test_verify_prompt_does_not_repeat_or_contradict_rules():
    for method, _ in files.METHODS.values():
        assert f"chat.{method}" not in generator.PROMPT and not (method.startswith("expect") and method in generator.PROMPT)
    for words in ("отличаться от исходного", "номеру шага", "проверяться до и после"):
        assert words not in generator.PROMPT
    for words in ("data со значениями плана", "methods", "не требуй метод"):
        assert words in generator.PROMPT


def test_live_persist_file_passes_structure_and_verify_gets_plan_data(user, db, flow_repos):
    task_id = research_task(db, user, flow_repos, 9, LIVE_DATA)
    assert advance(flow_repos, task_id, Model(answer(PERSIST_STEPS)))[:2] == ("generating", "research")
    add_research(db, task_id, PERSIST_STEPS, {5: "Авто"})
    accept = {"accepted": True, "reason": "Тест проверяет выбранную модель.",
              "criteria": [{"id": PERSIST_ID, "checked": True, "reason": "Подпись выбранного пункта проверена."}]}
    model = Model(accept)
    assert advance(flow_repos, task_id, model)[:2] == ("ready", None)
    task = user.request("GET", f"/api/tasks/{task_id}")
    assert db.execute("SELECT status, structure_ok, file_sha256 FROM qa.tests WHERE id = %s",
                      (task["test_id"],)).fetchone() == ("verified", True, PERSIST_SHA)
    request, = model.requests
    assert request["data"]["data"] == LIVE_DATA and request["data"]["methods"] == list(generator.METHODS)
    assert request["data"]["criteria"] == [CRITERIA[9]] and "expectText" in request["data"]["file"]
    run = user.request("GET", f"/api/runs/{task['first_run_id']}")
    user.request("POST", f"/api/runs/{run['id']}/cancel", {
        "expected_version": run["version"], "idempotency_key": secrets.token_hex(8)})


def text_check(expected=HAIKU):
    return op("text", MODEL, expected=expected, criterion=PERSIST_ID)


@pytest.mark.parametrize("steps,data,code", [
    ([op("open"), op("select", MODEL, option=HAIKU), text_check()], LIVE_DATA, "reload_missing"),
    ([op("open"), op("select", MODEL, option=HAIKU), text_check(), op("reload"), text_check("Claude Sonnet 5.5")],
     LIVE_DATA, "expected_not_in_plan"),
    ([op("open"), op("select", MODEL, option=HAIKU), op("reload"), text_check()], LIVE_DATA, "not_checked_before_reload"),
    ([op("open"), op("select", MODEL, option=HAIKU), text_check(), op("reload"), op("select", MODEL, option=HAIKU),
      text_check()], LIVE_DATA, "value_set_after_reload"),
    ([op("open"), text_check(), op("reload"), text_check()], LIVE_DATA, "value_not_set"),
    ([op("open"), op("select", MODEL, option="Авто"), text_check("Авто"), op("reload"), text_check("Авто")],
     {"model_label": "Авто"}, "auto_selected"),
    ([op("open"), op("select", MODEL, option=HAIKU), op("reload")], LIVE_DATA, "no_assertions"),
])
def test_wrong_persist_files_are_rejected_before_verify_model(steps, data, code):
    plan = PERSIST_PLAN | {"data": data}
    with pytest.raises(files.Rejected) as error:
        files.structure(steps, plan, files.assertions(steps), "model-reload")
    assert error.value.code == code


def test_live_persist_steps_pass_structure_without_initial_check():
    files.structure(PERSIST_STEPS, PERSIST_PLAN, files.assertions(PERSIST_STEPS), "model-reload")
    assert files.render(files.title_for(PERSIST_PLAN), PERSIST_STEPS) == (
        "\n".join([files.IMPORT, "", f"{files.OPEN_PREFIX}{files.literal(CRITERIA[9]['requirement'])}{files.OPEN_SUFFIX}",
                   *(files.render_step(item, index) for index, item in enumerate(PERSIST_STEPS, 1)), files.CLOSE])
        + "\n").encode()
    assert files.digest(files.render(files.title_for(PERSIST_PLAN), PERSIST_STEPS)) == PERSIST_SHA
