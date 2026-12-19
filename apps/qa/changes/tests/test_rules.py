import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from apps.qa.changes import rules
from apps.qa.changes.reader import CHAT, TESTS, ChangesError, Repositories, read_catalog, read_changes
from apps.qa.changes.rules import DIFF_REASONS, RULES_SHA, select_checks
from apps.qa.changes.tests.test_reader import DESCRIPTIONS, commit_files, init
from apps.qa.changes.tests.test_reader import PERMANENT as PERMANENT_FILES

ROOT = Path(__file__).resolve().parents[4]
PERMANENT = {"auth-session", "conversation-isolation", "model-catalog", "model-session-boundary"}
PERMANENT_PATHS = {
    "web/store/conversations.ts": "Общее состояние интерфейса",
    "api/auth.py": "Вход и сеанс",
    "api/schema.sql": "Схема базы",
    "web/api/client.ts": "Общий клиент API",
    "api/routing.py": "Маршрутизация, провайдеры и выполнение заданий",
    "api/providers.py": "Маршрутизация, провайдеры и выполнение заданий",
}


def area(area_id, title, paths, scenarios=None):
    item = {"id": area_id, "title": title, "effect": "permanent" if scenarios is None else "scenarios", "paths": paths}
    return item if scenarios is None else item | {"scenarios": scenarios}


AREAS = [
    area("shared-state", "Общее состояние интерфейса", ["web/store/conversations.ts"]),
    area("auth", "Вход и сеанс", ["api/auth.py"]),
    area("db-schema", "Схема базы", ["api/schema.sql"]),
    area("api-shared", "Общий клиент API", ["web/api/*"]),
    area("routing", "Маршрутизация, провайдеры и выполнение заданий", ["api/routing.py", "api/providers.py"]),
    area("conversations-api", "API диалогов", ["api/conversations.py"],
         ["auth-session", "conversation-isolation", "chat-reply"]),
    area("models-api", "Каталог моделей", ["api/models_catalog.py"],
         ["model-catalog", "model-reload", "model-session-boundary", "chat-reply"]),
    area("thread", "Лента диалога", ["web/thread/*"], ["chat-reply"]),
    area("extras", "Экспорт", ["web/export.ts"], ["export"]),
    area("docs", "Тесты и документация", ["README.md", "api/tests/*"], []),
]


def scenario(scenario_id, required=True, permanent=True, trigger="rules", test_state="no_test"):
    return {"scenario_id": scenario_id, "required": required, "permanent": permanent,
            "trigger": trigger, "test_state": test_state}


def changes(paths=(), reason=None, states=None, tests=("tests/smoke.spec.ts",)):
    states = states or {}
    scenarios = [
        scenario("auth-session"),
        scenario("conversation-isolation"),
        scenario("model-catalog"),
        scenario("model-reload", required=False, permanent=False, trigger="task"),
        scenario("model-session-boundary"),
        scenario("chat-reply", required=False, permanent=False, trigger="separate_task"),
        scenario("export", required=False, permanent=False),
    ]
    for item in scenarios:
        item["test_state"] = states.get(item["scenario_id"], "no_test")
    known = reason is None
    return {
        "target": {}, "test_sha": "c" * 40,
        "diff_known": known, "diff_reason": reason, "paths": list(paths) if known else None,
        "history": None,
        "catalog": {"catalog_sha": "c" * 40, "path": "specs/scenarios.json", "scenarios": scenarios},
        "coverage_map": {"format": 1, "repository": "vibe-chat-app", "areas": copy.deepcopy(AREAS)},
        "tests": list(tests), "product": "",
    }


def required(result) -> set:
    return {check["scenario_id"] for check in result["checks"] if check["selection"] == "required"}


def checks(result) -> dict:
    return {check["scenario_id"]: check for check in result["checks"]}


class Selection(unittest.TestCase):
    def assert_complete(self, result):
        ids = [check["scenario_id"] for check in result["checks"]]
        self.assertEqual(ids, ["smoke", "auth-session", "conversation-isolation", "model-catalog",
                               "model-reload", "model-session-boundary", "chat-reply", "export"])
        for check in result["checks"]:
            self.assertEqual(set(check), {"scenario_id", "selection", "reason", "has_test"})
            self.assertIn(check["selection"], ("required", "excluded"))
            self.assertTrue(check["reason"].strip())
        self.assertEqual(result["rules_sha"], RULES_SHA)

    def test_local_change(self):
        data = changes(["api/models_catalog.py"])
        before = copy.deepcopy(data)
        result = select_checks(data, "model-reload")
        self.assertEqual(data, before)
        self.assert_complete(result)
        self.assertEqual(required(result), {"smoke", "model-reload", "model-catalog", "model-session-boundary"})
        by_id = checks(result)
        self.assertIn("«Каталог моделей»", by_id["model-catalog"]["reason"])
        self.assertIn("Сценарий задачи", by_id["model-reload"]["reason"])
        self.assertIn("не связаны", by_id["auth-session"]["reason"])
        self.assertIn("отдельной задаче", by_id["chat-reply"]["reason"])
        self.assertIn("«Каталог моделей»", by_id["chat-reply"]["reason"])
        self.assertIsNone(result["answer_quality_caveat"])

    def test_permanent_areas(self):
        for path, title in PERMANENT_PATHS.items():
            with self.subTest(path):
                result = select_checks(changes([path]))
                self.assert_complete(result)
                self.assertEqual(required(result), {"smoke"} | PERMANENT)
                self.assertIn(f"«{title}»", checks(result)["auth-session"]["reason"])
                self.assertEqual(checks(result)["chat-reply"]["selection"], "excluded")
                caveat = result["answer_quality_caveat"]
                if "routing" in path or "providers" in path:
                    self.assertIn(f"«{title}»", caveat)
                else:
                    self.assertIsNone(caveat)

    def test_unknown_diff(self):
        for reason, text in DIFF_REASONS.items():
            with self.subTest(reason):
                result = select_checks(changes(reason=reason), "model-reload")
                self.assert_complete(result)
                self.assertEqual(required(result), {"smoke", "model-reload"} | PERMANENT)
                self.assertIn(text, checks(result)["model-catalog"]["reason"])
                self.assertIn("diff неизвестен", checks(result)["export"]["reason"])
                self.assertIsNotNone(result["answer_quality_caveat"])

    def test_unknown_path(self):
        result = select_checks(changes(["web/new.ts", "README.md"]))
        self.assertEqual(required(result), {"smoke"} | PERMANENT)
        self.assertIn("web/new.ts", checks(result)["auth-session"]["reason"])
        self.assertNotIn("README.md", checks(result)["auth-session"]["reason"])
        self.assertIsNotNone(result["answer_quality_caveat"])
        many = select_checks(changes([f"web/new{number}.ts" for number in range(5)]))
        reason = checks(many)["auth-session"]["reason"]
        self.assertIn("web/new0.ts, web/new1.ts, web/new2.ts и ещё 2", reason)
        self.assertNotIn("web/new3.ts", reason)

    def test_paths_without_scenarios(self):
        data = changes(["README.md", "api/tests/test_x.py"])
        self.assertEqual(required(select_checks(data)), {"smoke"})
        self.assertEqual(required(select_checks(data, "model-reload")), {"smoke", "model-reload"})
        self.assertEqual(required(select_checks(changes([]))), {"smoke"})
        self.assertIsNone(select_checks(data)["answer_quality_caveat"])

    def test_union(self):
        result = select_checks(changes(["api/conversations.py", "api/auth.py", "web/new.ts",
                                        "api/models_catalog.py", "web/export.ts"]), "model-catalog")
        self.assert_complete(result)
        self.assertEqual(required(result), {"smoke", "export"} | PERMANENT)
        self.assertEqual(checks(result)["model-reload"]["selection"], "excluded")
        reason = checks(result)["auth-session"]["reason"]
        self.assertIn("«Вход и сеанс»", reason)
        self.assertIn("web/new.ts", reason)
        self.assertIn("«API диалогов»", reason)
        self.assertEqual(reason.count("Весь постоянный набор"), 2)
        self.assertTrue(checks(result)["model-catalog"]["reason"].startswith("Сценарий задачи."))

    def test_chat_reply(self):
        linked = changes(["web/thread/ChatThread.tsx", "api/conversations.py"])
        self.assertEqual(checks(select_checks(linked))["chat-reply"]["selection"], "excluded")
        self.assertIn("«Лента диалога»", checks(select_checks(linked))["chat-reply"]["reason"])
        separate = select_checks(linked, "chat-reply", separate_task=True)
        self.assertEqual(checks(separate)["chat-reply"]["selection"], "required")
        self.assertIn("chat-reply", separate["blocks_if_missing"])
        for task, flag in (("chat-reply", False), (None, True), ("model-reload", True)):
            with self.subTest(task=task, flag=flag), self.assertRaises(ChangesError) as error:
                select_checks(linked, task, separate_task=flag)
            self.assertEqual(error.exception.code, "rules_input_invalid")

    def test_model_reload(self):
        data = changes(["api/models_catalog.py"])
        reason = checks(select_checks(data))["model-reload"]
        self.assertEqual(reason["selection"], "excluded")
        self.assertIn("только как сценарий задачи", reason["reason"])
        self.assertEqual(checks(select_checks(data, "model-reload"))["model-reload"]["selection"], "required")

    def test_additions(self):
        data = changes(["README.md"])
        base = select_checks(data)
        added = select_checks(data, additions=[{"scenario_id": "auth-session", "reason": "Затронут выход"}])
        self.assertEqual(required(added), {"smoke", "auth-session"})
        self.assertEqual(checks(added)["auth-session"]["reason"], "Добавлено моделью: Затронут выход")
        same = select_checks(changes(["api/auth.py"]), additions=[{"scenario_id": "auth-session", "reason": "x"}])
        self.assertNotIn("Добавлено моделью", checks(same)["auth-session"]["reason"])
        rejected = [
            {"scenario_id": "unknown", "reason": "Причина"},
            {"scenario_id": "auth-session", "reason": "  "},
            {"scenario_id": "auth-session"},
            {"scenario_id": "chat-reply", "reason": "Проверить ответ"},
            {"scenario_id": "model-reload", "reason": "Проверить модель"},
            {"scenario_id": "smoke", "reason": "Не нужен", "selection": "excluded"},
            {"scenario_id": "model-catalog", "reason": "Не нужен", "selection": "excluded"},
            "auth-session",
        ]
        for addition in rejected:
            with self.subTest(addition), self.assertRaises(ChangesError) as error:
                select_checks(data, additions=[addition])
            self.assertEqual(error.exception.code, "addition_rejected")
        self.assertTrue(required(base) <= required(added))

    def test_model_cannot_remove(self):
        data = changes(["api/auth.py"], states={"model-catalog": "present"})
        base = select_checks(data, "model-reload")
        for addition in ({"scenario_id": "model-catalog", "reason": "Исключить", "selection": "excluded"},
                         {"scenario_id": "smoke", "reason": "Исключить", "selection": "excluded"}):
            with self.subTest(addition), self.assertRaises(ChangesError):
                select_checks(data, "model-reload", additions=[addition])
        again = select_checks(data, "model-reload", additions=[{"scenario_id": "smoke", "reason": "Повтор"}])
        self.assertEqual(again, base)

    def test_has_test_and_blocking(self):
        states = {"auth-session": "present", "conversation-isolation": "file_missing", "export": "present"}
        result = select_checks(changes(["api/auth.py", "web/export.ts"], states=states), "model-reload")
        by_id = checks(result)
        self.assertTrue(by_id["smoke"]["has_test"])
        self.assertTrue(by_id["auth-session"]["has_test"])
        self.assertFalse(by_id["conversation-isolation"]["has_test"])
        self.assertFalse(by_id["model-catalog"]["has_test"])
        self.assertFalse(by_id["model-reload"]["has_test"])
        self.assertTrue(by_id["export"]["has_test"])
        self.assertEqual(by_id["conversation-isolation"]["selection"], "required")
        self.assertEqual(result["blocks_if_missing"],
                         ["smoke", "auth-session", "conversation-isolation", "model-catalog",
                          "model-reload", "model-session-boundary"])
        unlinked = select_checks(changes(["web/export.ts"], tests=()))
        self.assertFalse(checks(unlinked)["smoke"]["has_test"])
        self.assertEqual(checks(unlinked)["export"]["selection"], "required")
        self.assertEqual(unlinked["blocks_if_missing"], ["smoke"])

    def test_invalid_input(self):
        def without(key):
            data = changes(["README.md"])
            del data[key]
            return data

        broken = {
            "нет каталога": without("catalog"),
            "нет карты": without("coverage_map"),
            "нет diff_known": without("diff_known"),
            "пустой каталог": changes() | {"catalog": {"scenarios": []}},
            "diff без путей": changes() | {"paths": None},
            "пути при неизвестном diff": changes(reason="base_unknown") | {"paths": ["README.md"]},
            "неизвестная причина": changes(reason="other"),
            "не словарь": [],
        }
        for name, data in broken.items():
            with self.subTest(name), self.assertRaises(ChangesError) as error:
                select_checks(data)
            self.assertEqual(error.exception.code, "rules_input_invalid")
        for task in ("unknown", "smoke", ["auth-session"]):
            with self.subTest(task=task), self.assertRaises(ChangesError):
                select_checks(changes(["README.md"]), task)

    def test_rules_sha(self):
        path = Path(rules.__file__)
        expected = subprocess.run(["git", "hash-object", "--no-filters", str(path)],
                                  capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(RULES_SHA, expected)
        self.assertRegex(RULES_SHA, r"^[0-9a-f]{40}$")


def _resolve(path: str, short: str) -> str | None:
    result = subprocess.run(["git", "-C", path, "rev-parse", "--verify", "--quiet", f"{short}^{{commit}}"],
                            capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                                                 "GIT_OPTIONAL_LOCKS": "0"})
    return result.stdout.strip() if result.returncode == 0 else None


class RealCopies(unittest.TestCase):
    BUILD, BASE, CATALOG = "b2fdf51", "c5b5b0b", "2c04549"

    @classmethod
    def setUpClass(cls):
        paths = {
            CHAT: os.environ.get("VIBE_CHAT_APP_DIR") or str(ROOT.parent / CHAT),
            TESTS: os.environ.get("VIBE_CHAT_E2E_DIR") or str(ROOT.parent / TESTS),
        }
        try:
            cls.repositories = Repositories(paths)
        except ChangesError:
            raise unittest.SkipTest("нет копий, задайте VIBE_CHAT_APP_DIR и VIBE_CHAT_E2E_DIR")
        cls.commit, cls.base = _resolve(paths[CHAT], cls.BUILD), _resolve(paths[CHAT], cls.BASE)
        cls.test_sha = _resolve(paths[TESTS], cls.CATALOG)
        if not (cls.commit and cls.base and cls.test_sha):
            raise unittest.SkipTest("в копиях нет нужных commit")

    def test_demo_a(self):
        target = {"environment": "demo-a", "version_no": 4, "commit_sha": self.commit,
                  "base_sha": self.base, "release_ref": None}
        data = read_changes(target, self.test_sha, self.repositories)
        self.assertEqual(data["paths"], ["apps/chat/api/app/executor.py", "apps/chat/api/tests/test_run_access.py"])
        result = select_checks(data, "model-reload")
        self.assertEqual(required(result), {"smoke", "model-reload"} | PERMANENT)
        by_id = checks(result)
        for scenario_id in PERMANENT:
            self.assertEqual(by_id[scenario_id]["reason"],
                             "Весь постоянный набор: изменения в области "
                             "«Маршрутизация, провайдеры и выполнение заданий».")
        self.assertEqual(by_id["chat-reply"]["selection"], "excluded")
        self.assertIn("Маршрутизация", result["answer_quality_caveat"])

    def test_every_product_file(self):
        data = read_catalog(self.repositories, self.test_sha)
        entries = self.repositories.tree(CHAT, self.commit)
        files = sorted(path for path, (_, kind, _, _) in entries.items() if kind == "blob")
        self.assertGreater(len(files), 100)
        for path in files:
            with self.subTest(path):
                result = select_checks(data | {"diff_known": True, "diff_reason": None, "paths": [path]})
                self.assertFalse(any("карте покрытия" in check["reason"] for check in result["checks"]))
                self.assertIn("smoke", required(result))


class WorkingCatalog(unittest.TestCase):
    def test_permanent_tests(self):
        source = Path(os.environ.get("VIBE_CHAT_E2E_DIR") or ROOT.parent / TESTS)
        if not all((source / name).is_file() for name in DESCRIPTIONS):
            self.skipTest(f"в {source} нет каталога, задайте VIBE_CHAT_E2E_DIR")
        catalog = json.loads((source / "specs/scenarios.json").read_bytes())
        names = DESCRIPTIONS + ["tests/smoke.spec.ts"] + [item["test_file"] for item in catalog["scenarios"] if item["test_file"]]
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            chat = init(base / CHAT)
            commit_files(chat, {"README.md": b"x\n"}, "Чат")
            tests = init(base / TESTS)
            sha = commit_files(tests, {name: (source / name).read_bytes() for name in names}, "Каталог")
            data = read_catalog(Repositories({CHAT: str(chat), TESTS: str(tests)}), sha)
        for task_scenario in (None, "model-reload"):
            with self.subTest(task_scenario):
                result = select_checks(data | {"diff_known": False, "diff_reason": "base_unknown", "paths": None},
                                       task_scenario)
                self.assertEqual(required(result), {"smoke"} | PERMANENT | ({task_scenario} - {None}))
                self.assertEqual({key: check["has_test"] for key, check in checks(result).items()},
                                 {"smoke": True, "model-reload": False, "chat-reply": False} | dict.fromkeys(PERMANENT, True))
        self.assertEqual(set(PERMANENT_FILES), PERMANENT)


if __name__ == "__main__":
    unittest.main()
