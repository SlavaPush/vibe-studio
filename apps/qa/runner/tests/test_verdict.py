import unittest

from apps.qa.runner import queue, verdict

A, B = "a" * 40, "b" * 40
FAILED = ("Тест не пройден.",)
PASSED = dict(result="passed", category=None, assertion=None, reasons=())
LOCATOR = dict(category="test", assertion=None)
TIMEOUT = dict(category="test", assertion=None, reasons=("timedOut", "Тест не пройден."))
FIXTURE = dict(category="unknown", assertion=None)
NO_ID = dict(category="assertion", assertion=None)
LOST = dict(result="blocked", category="environment", assertion=None, reasons=("report.json: missing",),
            omission="missing")
CORRUPT = dict(result="blocked", category="environment", assertion=None, reasons=("report.json: corrupt",))
SKIPPED = dict(result="blocked", category="test", assertion=None, reasons=("skipped",), omission="skipped")
INTERRUPTED = dict(result="blocked", category="environment", assertion=None, reasons=("interrupted",))
STALE = dict(result="stale", category="environment", assertion=None, reasons=(verdict.INSTANCE_CHANGED,))
UNCONFIRMED = dict(result="blocked", category="environment", assertion=None, reasons=(verdict.UNCONFIRMED,))
PROVIDER = dict(result="blocked", category="environment", assertion=None, reasons=("provider_unavailable",))
CONFIRMED = "Утверждение a6 нарушено в двух попытках."


def attempt(number=1, scenario="model-reload", status="finished", result="failed", category="assertion",
            assertion="a6", reasons=FAILED, omission=None):
    return {"scenario_id": scenario, "number": number, "status": status, "result": result, "category": category,
            "assertion_id": assertion, "reasons": list(reasons), "omission": omission}


def pair(first, second, scenario="model-reload"):
    return [attempt(1, scenario, **first), attempt(2, scenario, **second)]


def check(scenario, selection="required", has_test=True):
    return {"scenario_id": scenario, "selection": selection, "has_test": has_test, "reason": "x"}


def observation(commit=A, instance="one", error=None):
    return {"at": "2026-12-20T10:00:00Z", "phase": "during", "commit": commit, "instance": instance, "error": error}


class Retry(unittest.TestCase):
    def test_table(self):
        for scenario, item, expected in (
            ("model-reload", attempt(**PASSED), False),
            ("model-reload", attempt(), True),
            ("model-reload", attempt(**LOCATOR), True),
            ("model-reload", attempt(**TIMEOUT), True),
            ("model-reload", attempt(**FIXTURE), True),
            ("model-reload", attempt(**NO_ID), True),
            ("model-reload", attempt(**LOST), True),
            ("model-reload", attempt(**CORRUPT), True),
            ("model-reload", attempt(**SKIPPED), True),
            ("model-reload", attempt(**INTERRUPTED), True),
            ("model-reload", attempt(**STALE), False),
            ("model-reload", attempt(**UNCONFIRMED), False),
            ("model-reload", attempt(2), False),
            ("model-reload", attempt(status="cancelled", result=None, category=None, assertion=None,
                                     reasons=("user_cancelled",)), False),
            ("model-reload", attempt(status="running", result=None, category=None, assertion=None, reasons=()), False),
            ("chat-reply", attempt(scenario="chat-reply"), True),
            ("chat-reply", attempt(scenario="chat-reply", **NO_ID), False),
            ("chat-reply", attempt(scenario="chat-reply", **LOCATOR), False),
            ("chat-reply", attempt(scenario="chat-reply", **FIXTURE), False),
            ("chat-reply", attempt(scenario="chat-reply", **PROVIDER), False),
            ("chat-reply", attempt(scenario="chat-reply", **STALE), False),
            ("chat-reply", attempt(scenario="chat-reply", **PASSED), False),
        ):
            with self.subTest(scenario=scenario, item=item):
                self.assertIs(verdict.retry_allowed(scenario, item), expected)

    def test_stops(self):
        for item, expected in ((attempt(**STALE), True), (attempt(**UNCONFIRMED), True), (attempt(), False),
                               (attempt(**INTERRUPTED), False), (attempt(**PASSED), False)):
            with self.subTest(item=item):
                self.assertIs(verdict.stops(item), expected)


class Scenario(unittest.TestCase):
    def assertResult(self, attempts, expected, reasons=None, *, scenario="model-reload", finished=True, **options):
        row = verdict.scenario_result(scenario, attempts, finished=finished, **options)
        self.assertEqual(None if row is None else (row["result"], row["category"], row["flaky"]), expected)
        if reasons is not None:
            self.assertEqual(row["reasons"], reasons)

    def test_two_attempts(self):
        for name, attempts, expected, reasons in (
            ("одинаковое нарушение", pair({}, {}), ("failed", "product", False), [*FAILED, CONFIRMED]),
            ("разные нарушения", pair({}, {"assertion": "a7"}), ("blocked", "unknown", True),
             [*FAILED, verdict.DIFFERENT_FAILURES]),
            ("успешный повтор", pair({}, PASSED), ("blocked", "unknown", True), [*FAILED, verdict.DIFFERENT_RESULTS]),
            ("успешный повтор после blocked", pair(CORRUPT, PASSED), ("blocked", "unknown", True),
             ["report.json: corrupt", verdict.DIFFERENT_RESULTS]),
            ("ошибка локатора дважды", pair(LOCATOR, LOCATOR), ("blocked", "test", False), [*FAILED, verdict.REPEATED]),
            ("таймаут до утверждения дважды", pair(TIMEOUT, TIMEOUT), ("blocked", "test", False),
             ["timedOut", *FAILED, verdict.REPEATED]),
            ("ошибка фикстуры дважды", pair(FIXTURE, FIXTURE), ("blocked", "unknown", False),
             [*FAILED, verdict.REPEATED]),
            ("нет assertion_id дважды", pair(NO_ID, NO_ID), ("blocked", "unknown", False),
             [*FAILED, verdict.NO_ASSERTION]),
            ("assertion_id только в первой", pair({}, NO_ID), ("blocked", "unknown", True),
             [*FAILED, verdict.DIFFERENT_FAILURES]),
            ("локатор, затем нарушение", pair(LOCATOR, {}), ("blocked", "unknown", True),
             [*FAILED, verdict.DIFFERENT_FAILURES]),
            ("потеря отчёта во второй", pair({}, LOST), ("blocked", "unknown", True),
             [*FAILED, "report.json: missing", verdict.DIFFERENT_RESULTS]),
            ("потеря отчёта дважды", pair(LOST, LOST), ("missing", "environment", False), ["report.json: missing"]),
            ("повреждённый отчёт дважды", pair(CORRUPT, CORRUPT), ("blocked", "environment", False),
             ["report.json: corrupt"]),
            ("разные ошибки среды и теста", pair(CORRUPT, SKIPPED), ("blocked", "unknown", False),
             ["report.json: corrupt", "skipped"]),
            ("пропуск дважды", pair(SKIPPED, SKIPPED), ("skipped", "test", False), ["skipped"]),
            ("прерывание второй", pair({}, INTERRUPTED), ("blocked", "environment", True), [*FAILED, "interrupted"]),
            ("смена версии во второй", pair({}, STALE), ("stale", "environment", True),
             [*FAILED, verdict.INSTANCE_CHANGED]),
            ("версия не подтверждена во второй", pair({}, UNCONFIRMED), ("blocked", "environment", True),
             [*FAILED, verdict.UNCONFIRMED]),
        ):
            with self.subTest(name):
                self.assertResult(attempts, expected, reasons)
                self.assertResult(list(reversed(attempts)), expected, reasons)

    def test_single_attempt(self):
        for name, item, expected, reasons in (
            ("пройдена", attempt(**PASSED), ("passed", None, False), []),
            ("нет повтора после нарушения", attempt(), ("blocked", "unknown", False), [*FAILED, "retry_missing"]),
            ("нет повтора после локатора", attempt(**LOCATOR), ("blocked", "test", False), [*FAILED, "retry_missing"]),
            ("нет повтора после потери отчёта", attempt(**LOST), ("missing", "environment", False),
             ["report.json: missing", "retry_missing"]),
            ("нет повтора после пропуска", attempt(**SKIPPED), ("skipped", "test", False), ["skipped", "retry_missing"]),
            ("прервана", attempt(**INTERRUPTED), ("blocked", "environment", False), ["interrupted", "retry_missing"]),
            ("смена версии", attempt(**STALE), ("stale", "environment", False), [verdict.INSTANCE_CHANGED]),
            ("версия не подтверждена", attempt(**UNCONFIRMED), ("blocked", "environment", False),
             [verdict.UNCONFIRMED]),
        ):
            with self.subTest(name):
                self.assertResult([item], expected, reasons)

    def test_retry_is_not_missing_while_expected(self):
        cancelled = attempt(2, status="cancelled", result=None, category=None, assertion=None,
                            reasons=("user_cancelled",))
        running = attempt(2, status="running", result=None, category=None, assertion=None, reasons=())
        for attempts in ([attempt()], [attempt(), running], [attempt(), cancelled], [attempt(**LOST), running]):
            with self.subTest(attempts=attempts):
                self.assertResult(attempts, None, finished=False)
        self.assertResult([attempt(**PASSED)], ("passed", None, False), [], finished=False)
        self.assertResult([attempt(**STALE)], ("stale", "environment", False), finished=False)
        self.assertResult(pair({}, {}), ("failed", "product", False), finished=False)
        self.assertResult([], None, finished=False)
        self.assertResult([attempt(status="running", result=None, category=None, assertion=None, reasons=())], None,
                          finished=False)

    def test_chat_reply(self):
        reply = "chat-reply"
        self.assertResult([attempt(scenario=reply, **PROVIDER)], ("blocked", "environment", False),
                          ["provider_unavailable", verdict.NO_CHAT_RETRY], scenario=reply, finished=False)
        self.assertResult([attempt(scenario=reply, **LOCATOR)], ("blocked", "test", False),
                          [*FAILED, verdict.NO_CHAT_RETRY], scenario=reply)
        self.assertResult([attempt(scenario=reply)], None, scenario=reply, finished=False)
        self.assertResult([attempt(scenario=reply)], ("blocked", "unknown", False), [*FAILED, "retry_missing"],
                          scenario=reply)
        self.assertResult(pair({}, {}, reply), ("failed", "product", False), [*FAILED, CONFIRMED], scenario=reply)
        self.assertResult([attempt(scenario=reply, **STALE)], ("stale", "environment", False),
                          [verdict.INSTANCE_CHANGED], scenario=reply)

    def test_without_attempts(self):
        self.assertResult([], ("missing", None, False), ["missing"])
        self.assertResult([], ("missing", None, False), ["missing", "Нет теста: model-reload."], present=False)
        self.assertResult([], ("missing", None, False), ["Нет теста, проверка не обязательна: model-reload."],
                          present=False, blocking=False)


class Conclusion(unittest.TestCase):
    CHECKS = [check("smoke"), check("model-reload"), check("auth-session"), check("chat-reply", "excluded", False)]
    PRESENT = {"smoke", "model-reload", "auth-session"}

    def conclude(self, attempts, *, checks=None, present=None, blocking=None, observations=None):
        return verdict.conclude(
            self.CHECKS if checks is None else checks, attempts,
            present=self.PRESENT if present is None else present,
            blocking=["smoke", "model-reload", "auth-session"] if blocking is None else blocking,
            observations=[observation()] if observations is None else observations, expected=A,
        )

    def passed(self, *scenarios):
        return [attempt(scenario=scenario, **PASSED) for scenario in scenarios]

    def test_table(self):
        violation = pair({}, {})
        flaky = pair({}, PASSED)
        for name, attempts, options, expected in (
            ("все пройдены", self.passed("smoke", "model-reload", "auth-session"), {}, ("pass", [])),
            ("одинаковое нарушение", self.passed("smoke", "auth-session") + violation, {},
             ("fail", [*FAILED, CONFIRMED])),
            ("нарушение и смена instance", self.passed("smoke", "auth-session") + violation,
             {"observations": [observation(), observation(instance="two")]},
             ("stale", [verdict.INSTANCE_CHANGED, *FAILED, CONFIRMED])),
            ("нарушение и смена версии во второй", self.passed("smoke", "auth-session") + pair({}, STALE), {},
             ("stale", [*FAILED, verdict.INSTANCE_CHANGED])),
            ("нарушение и неполный набор", self.passed("smoke") + violation, {},
             ("blocked", [*FAILED, CONFIRMED, "missing"])),
            ("нарушение и отсутствие обязательного теста", self.passed("smoke") + violation,
             {"present": {"smoke", "model-reload"}},
             ("blocked", [*FAILED, CONFIRMED, "missing", "Нет теста: auth-session."])),
            ("нарушение и отсутствие необязательного теста", self.passed("smoke") + violation,
             {"present": {"smoke", "model-reload"}, "blocking": ["smoke", "model-reload"]},
             ("fail", [*FAILED, CONFIRMED, "Нет теста, проверка не обязательна: auth-session."])),
            ("нестабильный сценарий", self.passed("smoke", "auth-session") + flaky, {},
             ("blocked", [*FAILED, verdict.DIFFERENT_RESULTS])),
            ("нет повтора", self.passed("smoke", "auth-session") + [attempt(**INTERRUPTED)], {},
             ("blocked", ["interrupted", "retry_missing"])),
            ("пропуск", self.passed("smoke", "model-reload") + pair(SKIPPED, SKIPPED, "auth-session"), {},
             ("blocked", ["skipped"])),
            ("версия не подтверждена", self.passed("smoke", "model-reload", "auth-session"),
             {"observations": [observation(), observation(None, None, "version_unavailable")]},
             ("blocked", [verdict.UNCONFIRMED])),
            ("переход A → B → A", self.passed("smoke", "auth-session") + violation,
             {"observations": [observation(A, "one"), observation(B, "two"), observation(A, "three")]},
             ("stale", [verdict.COMMIT_CHANGED, verdict.INSTANCE_CHANGED, *FAILED, CONFIRMED])),
            ("повторный выпуск того же SHA", self.passed("smoke", "model-reload", "auth-session"),
             {"observations": [observation(A, "one"), observation(A, "two")]}, ("stale", [verdict.INSTANCE_CHANGED])),
            ("смена версии и неполный набор", [attempt(scenario="smoke", **STALE)], {},
             ("stale", [verdict.INSTANCE_CHANGED, "missing"])),
            ("пустой набор", [], {"checks": [check("chat-reply", "excluded", False)]}, ("blocked", [verdict.EMPTY])),
            ("только необязательные без тестов", [],
             {"checks": [check("model-reload", has_test=False)], "present": set(), "blocking": []},
             ("blocked", [verdict.EMPTY, "Нет теста, проверка не обязательна: model-reload."])),
            ("неполный набор", self.passed("smoke"), {}, ("blocked", ["missing"])),
        ):
            with self.subTest(name):
                self.assertEqual(self.conclude(attempts, **options), expected)

    def test_excluded_scenario_is_ignored(self):
        attempts = self.passed("smoke", "model-reload", "auth-session")
        attempts.append(attempt(scenario="chat-reply", **LOCATOR))
        self.assertEqual(self.conclude(attempts), ("pass", []))

    def test_priority_keeps_all_reasons(self):
        attempts = [attempt(scenario="smoke", **PASSED), *pair({}, {}), attempt(scenario="auth-session", **CORRUPT)]
        conclusion, reasons = self.conclude(attempts, observations=[observation(), observation(B, "two")])
        self.assertEqual(conclusion, "stale")
        self.assertEqual(reasons, [verdict.COMMIT_CHANGED, verdict.INSTANCE_CHANGED, *FAILED, CONFIRMED,
                                   "report.json: corrupt", "retry_missing"])
        self.assertEqual(self.conclude(attempts)[0], "blocked")

    def test_results_match_conclusion(self):
        attempts = [attempt(scenario="smoke", **PASSED), *pair({}, {}), attempt(2, "auth-session", **PASSED),
                    attempt(scenario="auth-session", **CORRUPT)]
        rows = verdict.results(self.CHECKS, attempts, finished=True, present=self.PRESENT,
                               blocking=["smoke", "model-reload", "auth-session"])
        self.assertEqual([(row["scenario_id"], row["result"], row["category"], row["flaky"]) for row in rows], [
            ("smoke", "passed", None, False), ("model-reload", "failed", "product", False),
            ("auth-session", "blocked", "unknown", True),
        ])
        self.assertEqual(self.conclude(attempts)[0], "blocked")


class Version(unittest.TestCase):
    def test_table(self):
        for name, observations, expected in (
            ("одна сборка", [observation(), observation()], ([], [])),
            ("другой SHA", [observation(B)], ([verdict.COMMIT_CHANGED], [])),
            ("переход A → B → A", [observation(A, "one"), observation(B, "two"), observation(A, "three")],
             ([verdict.COMMIT_CHANGED, verdict.INSTANCE_CHANGED], [])),
            ("повторный выпуск того же SHA", [observation(A, "one"), observation(A, "two")],
             ([verdict.INSTANCE_CHANGED], [])),
            ("ошибка чтения", [observation(), observation(None, None, "version_unavailable")], ([], [verdict.UNCONFIRMED])),
            ("commit равен null", [observation(None)], ([], [verdict.UNCONFIRMED])),
            ("нет измерений", [], ([], [])),
        ):
            with self.subTest(name):
                self.assertEqual(verdict.version(observations, A), expected)


class Summary(unittest.TestCase):
    def data(self, result="failed", versions=True, **changes):
        record = {"time": "2026-12-20T10:00:00+00:00", "phase": "after", "commit": A, "instance": "one"}
        return {"result": result, "problems": [], "cleanup_errors": [], "versions": [record] if versions else [],
                "reasons": [{"result": "failed", "reason": "тест не прошёл"}] if result == "failed" else []} | changes

    def test_table(self):
        own = [observation()]
        for name, data, observations, stopping, expected in (
            ("нарушение", self.data(), own, False, ("failed", ["Тест не пройден."])),
            ("instance предыдущей попытки", self.data(), [observation(instance="old"), *own], False,
             ("stale", [verdict.INSTANCE_CHANGED, "Тест не пройден."])),
            ("версия не измерена", self.data("blocked", False, problems=["среда не зарегистрирована"]), [], False,
             ("blocked", ["среда не зарегистрирована", verdict.UNCONFIRMED])),
            ("запись реестра изменилась", self.data("stale", False, registry_changed=True), [], False,
             ("stale", [verdict.REGISTRY_CHANGED])),
            ("ошибка чтения версии", self.data(), [*own, observation(None, None, "version_unavailable")], False,
             ("blocked", [verdict.UNCONFIRMED, "Тест не пройден."])),
            ("остановка исполнителя", self.data(), own, True, ("blocked", ["Тест не пройден.", "interrupted"])),
            ("остановка до измерения", self.data("blocked", False, problems=["запуск прерван"]), [], True,
             ("blocked", ["запуск прерван", "interrupted"])),
        ):
            with self.subTest(name):
                self.assertEqual(queue.summary(data, observations, stopping, A), expected)


if __name__ == "__main__":
    unittest.main()
