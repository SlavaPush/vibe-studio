import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apps.qa.changes.reader import CHAT, TESTS, Repositories
from apps.qa.changes.tests.test_reader import commit_files, init
from apps.qa.runner import generate

ROOT = Path(__file__).resolve().parents[4]
E2E = Path(os.environ.get("VIBE_CHAT_E2E_DIR", ROOT.parent / "vibe-chat-e2e"))
EXAMPLES = json.loads((E2E / "generated" / "examples.json").read_text())["valid"]
MESSAGE = {"role": "textbox", "name": "Сообщение"}


def plan_for(steps, criteria=None, **extra):
    data = {}
    for op in steps:
        for name in ("value", "option", "expected"):
            if isinstance(op.get(name), str):
                data[f"v{len(data)}"] = op[name]
    ids = criteria or sorted({op["criterion"] for op in steps if "criterion" in op})
    return {"criteria": [{"id": cid, "requirement": extra.get("requirement", "Проверка"), "action": "Действие",
                          "expected": "Результат"} for cid in ids], "data": data, "checks": []}


def reply(*steps):
    return [{"action": "open"}, *steps]


FILL = {"action": "fill", "target": MESSAGE, "value": "Привет"}
VALUE = {"action": "value", "target": MESSAGE, "expected": "Привет", "criterion": "c1"}
SEND = {"action": "send"}
RECEIVED = {"action": "replyReceived", "criterion": "c1"}


class Render(unittest.TestCase):
    def test_same_bytes_as_checker_examples(self):
        self.assertEqual(len(EXAMPLES), 7)
        for example in EXAMPLES:
            with self.subTest(example["name"]):
                self.assertEqual(generate.render(example["title"], example["steps"]), example["file"].encode())

    def test_render_rejects_what_protocol_rejects(self):
        cases = {
            "send": [{"action": "open"}, {"action": "send", "target": {"role": "button", "name": "Отправить"}}],
            "click send": [{"action": "open"}, {"action": "click", "target": {"role": "button", "name": "Отправить"}}],
            "no open": [{"action": "reload"}],
            "two opens": [{"action": "open"}, {"action": "open"}],
            "control": [{"action": "open"}, {"action": "fill", "target": MESSAGE, "value": "a\nb"}],
            "too many": [{"action": "open"}] + [{"action": "reload"}] * 20,
        }
        for name, steps in cases.items():
            with self.subTest(name), self.assertRaises(generate.Rejected):
                generate.render("Заголовок", steps)
        with self.assertRaises(generate.Rejected):
            generate.render("x" * 201, [{"action": "open"}])

    def test_executed_operations_and_observations(self):
        research = {"operations": [
            {"op": {"action": "open"}, "status": "ok"},
            {"op": {"action": "click", "target": {"role": "button", "name": "Нет"}}, "status": "unresolved"},
            {"op": {"action": "text", "target": {"role": "combobox", "name": "Модель"}, "expected": "A", "criterion": "c1"},
             "status": "mismatch", "criterion": "c1", "expected_source": "plan", "expected": "A", "observed": "Авто",
             "truncated": False},
            {"op": {"action": "reload"}, "status": "blocked"},
        ]}
        steps, observations = generate.executed(research)
        self.assertEqual([op["action"] for op in steps], ["open", "text"])
        self.assertEqual(observations, [{"step": 2, "assertion_id": "a2", "criterion_id": "c1", "expected_source": "plan",
                                         "expected": "A", "observed": "Авто", "truncated": False}])
        with self.assertRaises(generate.Rejected):
            generate.executed({"operations": [{"op": {"action": "open"}, "status": "rejected"}]})

    def test_task_scenario_and_title(self):
        plan = {"criteria": [{"requirement": "  Выбранная\nмодель  " + "я" * 300}], "checks": [
            {"scenario_id": "smoke", "selection": "required", "reason": "Обязательный минимум."},
            {"scenario_id": "model-reload", "selection": "required", "reason": "Сценарий задачи."}]}
        self.assertEqual(generate.task_scenario(plan, "tsk_1"), "model-reload")
        self.assertEqual(len(generate.title_for(plan)), 200)
        self.assertTrue(generate.title_for(plan).startswith("Выбранная модель я"))
        with self.assertRaises(generate.Rejected):
            generate.task_scenario({"checks": plan["checks"][:1]}, "tsk_1")


class Structure(unittest.TestCase):
    def check(self, steps, plan=None, scenario="tsk_1", stored=None, observations=()):
        plan = plan or plan_for(steps)
        generate.structure(steps, plan, generate.assertions(steps) if stored is None else stored, scenario, observations)

    def rejected(self, code, steps, plan=None, scenario="tsk_1", stored=None, observations=()):
        with self.assertRaises(generate.Rejected) as caught:
            self.check(steps, plan, scenario, stored, observations)
        self.assertEqual(caught.exception.code, code)

    def test_valid_examples(self):
        for example in EXAMPLES[:5]:
            with self.subTest(example["name"]):
                self.check(example["steps"])

    def test_persistence_rules(self):
        model = EXAMPLES[0]["steps"][:6]
        theme = EXAMPLES[3]["steps"]
        self.rejected("auto_selected", [*model[:2], dict(model[2], option="Авто"), dict(model[3], expected="Авто"),
                                          model[4], dict(model[5], expected="Авто")])
        self.rejected("value_set_after_reload", [*model[:5], model[2], model[5]])
        self.rejected("value_not_set", [*model[:5], dict(model[5], expected="Авто")], scenario="model-reload")
        self.rejected("value_not_set", [*model[:5], dict(model[5], expected="Другая модель")])
        self.rejected("not_checked_before_reload", [model[0], model[1], model[2], model[4], model[5]])
        self.rejected("persisted_value_unchecked", [*model[:5], {"action": "hidden", "target": {"role": "heading",
                      "name": "Вход в vibe-chat"}, "criterion": "c1"}])
        self.check([theme[0], *theme[2:]])
        language = {"role": "combobox", "name": "Язык"}
        self.rejected("initial_unknown", [
            {"action": "open"}, {"action": "select", "target": language, "option": "English"},
            {"action": "text", "target": language, "expected": "English", "criterion": "c1"}, {"action": "reload"},
            {"action": "text", "target": language, "expected": "English", "criterion": "c1"}])
        self.rejected("reload_missing", model[:4], scenario="model-reload")
        self.rejected("no_assertion_after_action", [*model[:4], model[4]])

    def test_persistence_rules_follow_plan(self):
        dialog = {"role": "button", "name": "Новый диалог"}
        listed = {"action": "visible", "target": dict(dialog, scope=[{"role": "list"}]), "criterion": "c1"}
        create, reload = {"action": "click", "target": dialog}, {"action": "reload"}
        created = [{"action": "open"}, create, listed, reload, listed]
        plan = dict(plan_for(created), data={"name": "Новый диалог"})
        self.check(created, plan)
        self.rejected("value_not_set", created, plan, "model-reload")
        self.rejected("not_checked_before_reload", [*created[:2], *created[3:]], plan)
        self.rejected("value_unchanged", [created[0], listed, *created[1:]], plan)
        self.rejected("no_assertion_after_action", created[:4], plan)

        model = EXAMPLES[0]["steps"][:6]
        reset = [model[0], *model[2:5], dict(model[5], expected="Авто")]
        self.check(reset)
        self.rejected("value_not_set", reset, scenario="model-reload")
        self.rejected("value_not_set", [*reset[:2], *reset[3:]])

        about = {"role": "heading", "name": "О приложении"}
        window = [{"action": "open"}, {"action": "click", "target": {"role": "button", "name": "О приложении"}},
                  {"action": "visible", "target": about, "criterion": "c1"}, reload,
                  {"action": "hidden", "target": about, "criterion": "c1"}]
        self.check(window)
        self.rejected("persisted_value_unchecked", [*window[:2], *window[3:]])

    def test_each_criterion_is_checked_after_its_action(self):
        about = {"role": "heading", "name": "О приложении"}
        steps = [{"action": "open"}, {"action": "click", "target": {"role": "button", "name": "О приложении"}},
                 {"action": "visible", "target": about, "criterion": "c1"},
                 {"action": "click", "target": {"role": "button", "name": "Закрыть"}},
                 {"action": "hidden", "target": about, "criterion": "c2"}]
        self.check(steps)
        self.rejected("no_assertion_after_action", [steps[0], steps[2], steps[1], *steps[3:]])
        self.rejected("no_assertion_after_action", steps[:4], plan_for(steps, criteria=["c1"]))
        self.rejected("criterion_unchecked", [*steps[:2], *steps[3:]], plan_for(steps))

    def test_initial_value_is_trusted_only_when_observed(self):
        model = EXAMPLES[0]["steps"][:6]
        auto = [model[0], dict(model[1], expected="Claude Haiku 5.5"), dict(model[2], option="Авто"),
                dict(model[3], expected="Авто"), model[4], dict(model[5], expected="Авто")]
        plan = plan_for(auto)
        self.rejected("auto_selected", auto, plan, observations=[{"step": 2, "observed": "Авто"}])
        self.rejected("auto_selected", auto, plan)
        draft = EXAMPLES[1]["steps"]
        claimed = [draft[0], dict(draft[1], expected="Другой текст"), *draft[2:]]
        self.check(claimed, plan_for(claimed))
        self.rejected("value_unchanged", claimed, plan_for(claimed), observations=[{"step": 2, "observed": "Черновик QA-3.6"}])
        self.check(draft, observations=[{"step": 2, "observed": ""}])
        theme = EXAMPLES[3]["steps"]
        self.rejected("value_unchanged", theme, observations=[{"step": 2, "observed": True}])

    def test_kind_follows_operations_and_scenario(self):
        create = [{"action": "open"}, {"action": "click", "target": {"role": "button", "name": "Новый диалог"}}]
        empty = [*create, {"action": "value", "target": MESSAGE, "expected": "", "criterion": "c1"}]
        listed = [*create, {"action": "visible", "target": {"role": "button", "name": "Переименовать диалог «Новый диалог»"},
                            "criterion": "c1"}]
        for steps, requirement in (
            (empty, "В новом диалоге поле «Сообщение» пустое, ответа ассистента нет"),
            (listed, "После обновления списка диалогов виден новый диалог"),
            (listed, "Подпись диалога совпадает с каталогом названий, GET /api/models не меняется"),
            (EXAMPLES[1]["steps"], "Текст в поле «Сообщение» сохраняется после обновления, ответ не запрашивается"),
        ):
            with self.subTest(requirement):
                self.check(steps, plan_for(steps, requirement=requirement))
        self.rejected("reply_scenario", [*create, FILL, VALUE, SEND, RECEIVED])
        self.rejected("send_count", empty, scenario="chat-reply")

    def test_catalog_rules(self):
        steps = EXAMPLES[4]["steps"]
        self.rejected("catalog_not_compared", [steps[0], steps[2], {"action": "visible", "target": {
            "role": "option", "name": "Claude Haiku 5.5"}, "criterion": "c1"}], scenario="model-catalog")
        self.rejected("listbox_not_opened", [steps[0], steps[1], steps[3]])
        self.rejected("catalog_value_changed", [*steps[:4], {"action": "reload"}, steps[4]])
        self.rejected("catalog_value_changed", [steps[0], {"action": "select", "target": steps[2]["target"],
                                                           "option": "Авто"}, *steps[2:]])

    def test_links_and_data(self):
        steps = EXAMPLES[1]["steps"]
        stored = generate.assertions(steps)
        self.rejected("assertion_link", steps, stored=stored[:-1])
        self.rejected("assertion_link", steps, stored=[dict(stored[0], criterion_id="c2"), *stored[1:]])
        self.rejected("unknown_criterion", [*steps[:-1], dict(steps[-1], criterion="c9")], plan_for(steps))
        self.rejected("criterion_unchecked", steps, plan_for(steps, criteria=["c1", "c2"]))
        plan = plan_for(steps)
        plan["data"] = {"v": "Черновик QA-3.6"}
        self.rejected("expected_not_in_plan", steps, plan)
        plan["data"] = {"v": "", "w": "Другой текст"}
        self.rejected("not_in_plan", steps, plan)

    def test_reply_rules(self):
        plan = plan_for([FILL], criteria=["c1"], requirement="Чат отвечает на отправленное сообщение")
        other = dict(FILL, value="Пока")
        self.check(reply(FILL, VALUE, SEND, RECEIVED), plan, "chat-reply")
        self.rejected("reply_scenario", reply(FILL, VALUE, SEND, RECEIVED), plan)
        for code, steps in (
            ("send_count", (FILL, VALUE)), ("send_count", (FILL, SEND, FILL, SEND, RECEIVED)),
            ("reply_count", (FILL, SEND, VALUE)), ("reply_not_last", (FILL, SEND, RECEIVED, VALUE)),
            ("send_without_fill", (SEND, RECEIVED)), ("send_without_fill", (FILL, SEND, RECEIVED)),
            ("own_message_checked", (FILL, SEND, VALUE, RECEIVED)),
            ("plain_send", (FILL, {"action": "press", "target": MESSAGE, "key": "Enter"}, SEND, RECEIVED)),
        ):
            with self.subTest(code, steps=steps):
                self.rejected(code, reply(*steps), plan, "chat-reply")
        self.rejected("send_without_fill", reply(other, VALUE, SEND, RECEIVED),
                      plan_for([FILL, other], criteria=["c1"]), "chat-reply")


class Checker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        tests = init(cls.root / TESTS)
        cls.sha = commit_files(tests, {path: (E2E / path).read_bytes() for path in generate.CHECKER_FILES}, "check")
        chat = init(cls.root / CHAT)
        commit_files(chat, {"README.md": b"x\n"}, "chat")
        cls.repositories = Repositories({CHAT: str(chat), TESTS: str(tests)})

    def test_examples_and_rejection(self):
        for example in EXAMPLES:
            result = generate.check_file(example["file"].encode(), self.sha, self.repositories)
            self.assertTrue(result["ok"], example["name"])
            self.assertEqual(generate.parsed_steps(result), [
                {key: op[key] for key in ("action", *generate.METHODS[op["action"]][1]) if key in op}
                for op in example["steps"]])
        forged = EXAMPLES[0]["file"].replace("  await chat.reload()\n", "  await chat.reload()\n  page.keyboard.press('Enter')\n")
        result = generate.check_file(forged.encode(), self.sha, self.repositories)
        self.assertEqual((result["ok"], result["reason"], result["line"]), (False, "invalid_line", 9))

    def test_checker_failures(self):
        data = EXAMPLES[0]["file"].encode()
        with self.assertRaises(generate.CheckerFailed):
            generate.check_file(data, "0" * 40, self.repositories)
        with patch.dict(os.environ, {"QA_NODE": "node"}), self.assertRaises(generate.CheckerFailed):
            generate.check_file(data, self.sha, self.repositories)
        with patch.object(generate, "CHECK_TIMEOUT", 0.001), self.assertRaises(generate.CheckerFailed):
            generate.check_file(data, self.sha, self.repositories)
        with patch.object(generate, "digest", lambda value: "0" * 64), self.assertRaises(generate.CheckerFailed):
            generate.check_file(data, self.sha, self.repositories)
