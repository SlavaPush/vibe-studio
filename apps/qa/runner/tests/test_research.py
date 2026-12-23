import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

import psycopg
from psycopg.types.json import Jsonb

from access.tests import test_registry as db
from apps.qa.runner import attempt, catalog, checks, protocol, registry, research, sandbox, verdict, worker
from apps.qa.runner.tests.test_docker import Asleep, CHAT_SHA, ROOT, DockerCase, docker, port, tagged, waker
from infra.local import run_attempt

DIALOGS = {"role": "navigation", "name": "Диалоги"}
LIST = [DIALOGS, {"role": "list"}]
TITLE = "Проверка названия"
DATA = {"model": "Модель А", "auto": "Авто", "draft": "Черновик проверки", "title": TITLE, "empty": ""}
CRITERIA = [{"id": "c1", "source": "text", "requirement": "Проверка", "precondition": "Открыт чат.",
             "action": "Действие.", "expected": "Состояние сохраняется.", "scope": "Выбранная среда."}]


def op(action, role=None, name=None, scope=None, **extra):
    result = {"action": action}
    if role:
        result["target"] = {"role": role, "name": name} | ({"scope": scope} if scope else {})
    if action in protocol.ASSERTIONS:
        result["criterion"] = "c1"
    return result | extra


OPEN = op("open")
RELOAD = op("reload")


def never(info):
    return None


class Script:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.seen = []

    def __call__(self, info):
        self.seen.append(info)
        return self.answers.pop(0) if self.answers else None


class FakeProcess:
    def __init__(self, code):
        self.process = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


class Channel(unittest.TestCase):
    def channel(self, code):
        channel = research.Channel.__new__(research.Channel)
        channel.name = "fake"
        channel.process = FakeProcess(code).process
        channel.lines = research.queue.Queue()
        channel.reader = threading.Thread(target=channel.read, daemon=True)
        channel.reader.start()
        self.addCleanup(channel.close)
        return channel

    def receive(self, code, users=(), limit=5):
        channel = self.channel(code)
        return research.answer(channel, time.monotonic() + limit, lambda: None, list(users))

    def assertFinished(self, outcome, text, code, users=(), limit=5):
        with self.assertRaises(research.Finished) as caught:
            self.receive(code, users, limit)
        self.assertEqual(caught.exception.outcome, outcome)
        self.assertIn(text, caught.exception.reason)

    def test_valid_line(self):
        message = {"type": "ready", "chromium": "147"}
        self.assertEqual(self.receive(f"print({json.dumps(json.dumps(message))})"), message)

    def test_limits_and_damage(self):
        line = protocol.LIMITS["outputLine"] + 1
        self.assertFinished("blocked", "длиннее предела", f"import sys; sys.stdout.write('x' * {line})")
        channel = self.channel("import sys\nfor _ in range(20): sys.stdout.write('x' * 250000 + chr(10))")
        items = []
        while not items or items[-1][0] != "eof":
            items.append(channel.lines.get(timeout=10))
        self.assertEqual(items[-2], ("error", "превышен предел вывода программы"))
        self.assertLessEqual(sum(len(value) for kind, value in items if kind == "line"), protocol.LIMITS["output"])
        self.assertFinished("blocked", "нарушила протокол", "print('{\"type\": \"ready\"}')")
        self.assertFinished("blocked", "нарушила протокол", "print('not json')")
        self.assertFinished("blocked", "остановилась: login_failed", "print('{\"type\":\"error\",\"reason\":\"login_failed\"}')")
        self.assertFinished("blocked", "без ответа", "pass")
        started = time.monotonic()
        self.assertFinished("failed", "предел времени", "import time; time.sleep(30)", limit=1)
        self.assertLess(time.monotonic() - started, 5)

    def test_credentials_in_output(self):
        users = [{"login": "test-0123456789abcdef", "password": "abcdefghijkmnpqr"}]
        message = {"type": "ready", "chromium": "abcdefghijkmnpqr"}
        self.assertFinished("blocked", "данные входа", f"print({json.dumps(json.dumps(message))})", users)

    def test_closed_input(self):
        channel = self.channel("import sys; sys.stdin.close()")
        channel.process.wait(5)
        with self.assertRaises(research.Finished):
            for _ in range(200):
                channel.send({"type": "close"})
        started = time.monotonic()
        channel.close()
        self.assertLess(time.monotonic() - started, 5)


class ResearchCase(DockerCase):
    server_script = "research.mjs"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enterClassContext(patch.object(research, "RESEARCHES", cls.root / "researches"))

        def read(opener, url, phase):
            return checks.read_version(opener, cls.addresses[url], phase)

        cls.enterClassContext(patch.multiple(research, read_version=read, wake=waker(cls.addresses)))
        login, account = db.create_participant(display_name="Автор")
        cls.addClassCleanup(db.set_state, login, "revoke")
        cls.profile = "prt_" + secrets.token_hex(8)
        db.run("postgres", "INSERT INTO qa.profiles VALUES (%s, %s, 'Автор')", (cls.profile, account))
        cls.control_url = f"https://127.0.0.1:{port(cls.server, 8443)}/control"
        cls.enterClassContext(patch.object(research, "STAGE_POLL", 0.2))

    def setUp(self):
        self.control(conversations="ok", delay=0, bodyDelay=0, seed=[], suffix="", labelSuffix="", longLabel=None)

    def tearDown(self):
        db.run("postgres", "UPDATE environments.stage_requests SET state = 'released', lease_until = NULL"
                           " WHERE state <> 'released'")

    def assert_clean(self):
        for command in (("ps", "-a"), ("volume", "ls"), ("network", "ls")):
            self.assertEqual(docker(*command, "-q", "--filter", f"label={self.label}"), "")
        self.assertEqual(db.run("postgres", "SELECT count(*) FROM access.accounts WHERE state = 'active' AND kind = 'test'"),
                         [(0,)])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM qa.attempt_users WHERE revoked_at IS NULL").fetchone(),
                         (0,))

    def control(self, **mode):
        request = urllib.request.Request(self.control_url, data=json.dumps(mode).encode() if mode else None,
                                         method="POST" if mode else "GET")
        with checks.make_opener(sandbox.ROOT_CA).open(request, timeout=5) as response:
            return json.loads(response.read())

    def author(self):
        login, account = db.create_participant(display_name="Автор")
        self.addCleanup(db.set_state, login, "revoke")
        profile = "prt_" + secrets.token_hex(8)
        db.run("postgres", "INSERT INTO qa.profiles VALUES (%s, %s, 'Автор')", (profile, account))
        return login, profile

    def task(self, environment="stage", data=None, profile=None):
        task = "tsk_" + secrets.token_hex(8)
        target = Jsonb(registry.current(self.conn, environment)[0])
        with db.connect("postgres") as conn, conn.transaction():
            conn.execute("""
                INSERT INTO qa.tasks (id, author_id, author_name, suspension_seq, kind, text, target, mode, status,
                                      step, plan_version)
                VALUES (%s, %s, 'Автор', 0, 'text', 'Проверка', %s, 'mock', 'generating', 'research', 1)
            """, (task, profile or self.profile, target))
            conn.execute("""
                INSERT INTO qa.plans (task_id, version, status, approved_at, target, test_sha, rules_sha, diff_known,
                                      criteria, checks, data)
                VALUES (%s, 1, 'approved', now(), %s, %s, %s, false, %s, '[]', %s)
            """, (task, target, self.sha, "0" * 40, Jsonb(CRITERIA), Jsonb(data or DATA)))
            conn.execute("UPDATE qa.tasks SET created_at = created_at - interval '2 days' WHERE id = %s", (task,))
        return task

    def row(self, research_id):
        return self.conn.execute("SELECT status, outcome, reasons, stage_request FROM qa.researches WHERE id = %s",
                                 (research_id,)).fetchone()

    def explore(self, operations, clarify=never, environment="stage", conn=None, data=None, **kwargs):
        task = self.task(environment, data)
        done = research.run(conn or self.conn, task, operations, clarify, **kwargs)
        self.assert_clean()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM environments.stage_queue() WHERE object_id = %s",
                                           (task,)).fetchone(), (0,))
        if done["written"]:
            self.assertEqual(self.row(done["id"])[:2], (done["status"], done["outcome"]))
        return done

    def statuses(self, done):
        return [(entry["op"]["action"], entry["status"], entry["reason"]) for entry in done["result"]["operations"]]


class Operations(ResearchCase):
    def test_model_reload_discrepancy_continues(self):
        before = self.control()
        done = self.explore([
            OPEN, op("select", "combobox", "Модель", option="Модель А"),
            op("text", "combobox", "Модель", expected="Модель А"), RELOAD,
            op("text", "combobox", "Модель", expected="Модель А"), op("text", "combobox", "Модель", expected="Авто"),
        ])
        self.assertEqual(done["outcome"], "done", done["reasons"])
        self.assertEqual(self.statuses(done)[-3:], [("reload", "ok", None), ("text", "mismatch", None),
                                                    ("text", "ok", None)])
        self.assertEqual(done["result"]["discrepancies"], [{
            "index": 5, "criterion": "c1", "expected_source": "plan", "expected": "Модель А", "observed": "Авто",
            "truncated": False, "op": op("text", "combobox", "Модель", expected="Модель А"),
        }])
        self.assertGreaterEqual(done["result"]["denied_requests"], 2)
        after = self.control()
        self.assertEqual(after["runs"], before["runs"])
        self.assertEqual(after["hosts"].get("prod"), before["hosts"].get("prod"))
        self.assertEqual([v["phase"] for v in done["result"]["versions"]][0], "before")
        self.assertEqual(done["result"]["versions"][-1]["phase"], "after")

    def test_rename_ambiguity_and_scope(self):
        before = self.control()
        script = Script([op("visible", "button", "Новый диалог", LIST), *RENAME])
        done = self.explore([
            OPEN, op("click", "button", "Новый диалог", [DIALOGS]), op("visible", "button", "Новый диалог", [DIALOGS]),
            *RENAME,
        ], script)
        self.assertEqual(done["outcome"], "done", done["reasons"])
        self.assertEqual(len(script.seen), 1)
        self.assertEqual(script.seen[0]["reason"], "ambiguous")
        main = {"role": "main", "name": ""}
        self.assertEqual([item["scope"] for item in script.seen[0]["candidates"]], [
            [main, DIALOGS], [main, DIALOGS, {"role": "list", "name": ""}, {"role": "listitem", "name": ""}],
        ])
        self.assertEqual(self.statuses(done)[2:], [
            ("visible", "unresolved", "ambiguous"), ("visible", "ok", None), ("click", "ok", None),
            ("fill", "ok", None), ("press", "ok", None), ("visible", "ok", None), ("reload", "ok", None),
            ("visible", "ok", None),
        ])
        self.assertEqual(self.control()["renames"], before["renames"] + 1)
        self.assertEqual(done["result"]["clarifications"][0]["number"], 1)

    def test_theme_and_catalog(self):
        done = self.explore([
            OPEN, op("checked", "radio", "Тёмная тема", expected=False), op("click", "radio", "Тёмная тема"),
            op("checked", "radio", "Тёмная тема", expected=True), RELOAD, op("checked", "radio", "Тёмная тема", expected=True),
            op("text", "combobox", "Модель", expected="Авто"), op("click", "combobox", "Модель"),
            op("optionsEqualCatalog", "combobox", "Модель"), op("text", "combobox", "Модель", expected="Авто"),
        ])
        self.assertEqual(done["outcome"], "done", done["reasons"])
        self.assertTrue(all(status == "ok" for _, status, _ in self.statuses(done)), self.statuses(done))
        catalog = done["result"]["operations"][8]
        self.assertEqual((catalog["expected"], catalog["observed"], catalog["expected_source"]),
                         (["Модель А", "Модель Б"], ["Модель А", "Модель Б"], "api"))

    def test_draft_and_send_button(self):
        before = self.control()
        done = self.explore([
            OPEN, op("visible", "button", "Отправить"), op("fill", "textbox", "Сообщение", value="Черновик проверки"),
            op("value", "textbox", "Сообщение", expected="Черновик проверки"), op("visible", "button", "Отправить"),
            RELOAD, op("value", "textbox", "Сообщение", expected="Черновик проверки"),
        ])
        self.assertEqual(done["outcome"], "done", done["reasons"])
        entries = done["result"]["operations"]
        self.assertEqual([(e["observed"], e["enabled"]) for e in (entries[1], entries[4])],
                         [("present", False), ("present", True)])
        self.assertEqual(self.control()["runs"], before["runs"])

    def test_exact_name_scope_disabled_and_clarification_limit(self):
        script = Script([op("click", "button", "Повторить", [{"role": "region", "name": "Первая область"}]),
                         op("visible", "button", "Новый", [DIALOGS]), op("click", "button", "Недоступно")],
                        [op("click", "button", "Недоступно")])
        done = self.explore([OPEN, op("click", "button", "Повторить")], script)
        self.assertEqual(done["outcome"], "failed")
        self.assertIn("после 2 уточнений: disabled", done["reasons"][0])
        self.assertEqual(self.statuses(done)[1:], [
            ("click", "unresolved", "ambiguous"), ("click", "ok", None), ("visible", "mismatch", None),
            ("click", "unresolved", "disabled"), ("click", "unresolved", "disabled"),
        ])
        self.assertEqual(done["result"]["operations"][3]["observed"], "absent")
        self.assertEqual(len(script.seen), 2)

    def test_missing_scope_and_hidden(self):
        script = Script([op("hidden", "button", "Новый диалог", [{"role": "region", "name": "Третья область"}])])
        done = self.explore([OPEN, op("hidden", "heading", "Вход в vibe-chat"),
                             op("hidden", "button", "Новый диалог", [{"role": "region", "name": "Нет такой"}])], script)
        self.assertEqual(done["outcome"], "failed")
        self.assertEqual(self.statuses(done)[1:], [("hidden", "ok", None), ("hidden", "unresolved", "scope_not_found"),
                                                   ("hidden", "unresolved", "scope_not_found")])

    def test_conversations_error_and_delay(self):
        target = [OPEN, op("visible", "button", TITLE, [DIALOGS])]
        self.control(conversations="error")
        done = self.explore(target)
        self.assertEqual((done["outcome"], done["reasons"]), ("blocked", ["страница не готова: conversations_unavailable"]))
        self.control(conversations="ok", delay=14000)
        done = self.explore(target)
        self.assertEqual((done["outcome"], done["reasons"]), ("blocked", ["страница не готова: conversations_timeout"]))
        self.assertEqual(done["result"]["operations"][0]["page"]["conversations"], "pending")
        self.control(delay=3000)
        done = self.explore(target)
        self.assertEqual(done["outcome"], "done", done["reasons"])
        self.assertEqual(self.statuses(done)[1], ("visible", "mismatch", None))
        self.assertEqual(done["result"]["discrepancies"][0]["observed"], "absent")

    def test_foreign_address(self):
        before = self.control()
        done = self.explore([OPEN, op("click", "link", "Уйти"), op("visible", "button", "Новый диалог")])
        self.assertEqual(done["outcome"], "blocked")
        self.assertGreaterEqual(done["result"]["denied_requests"], 2)
        self.assertEqual(self.control()["hosts"].get("prod"), before["hosts"].get("prod"))


RENAME = [
    op("click", "button", "Переименовать диалог «Новый диалог»", [DIALOGS]),
    op("fill", "textbox", "Название диалога", value=TITLE), op("press", "textbox", "Название диалога", key="Enter"),
    op("visible", "button", TITLE, [DIALOGS]), RELOAD, op("visible", "button", TITLE, [DIALOGS]),
]


class Refusals(ResearchCase):
    def test_send_is_refused(self):
        before = self.control()
        for operations, reason in (
            ([OPEN, op("click", "button", "Отправить")], "send_forbidden"),
            ([OPEN, op("press", "textbox", "Сообщение", key="Enter")], "invalid_target"),
            ([OPEN, {"action": "evaluate", "code": "1"}], "unknown_action"),
            ([{"action": "open", "url": "https://prod.test"}], "unknown_field"),
            ([OPEN, op("fill", "textbox", "Сообщение", value="не из плана")], "not_in_plan"),
            ([OPEN, op("text", "combobox", "Модель", expected="Модель Б")], "not_in_plan"),
            ([OPEN, op("visible", "button", "Новый диалог") | {"criterion": "c9"}], "unknown_criterion"),
            ([OPEN] * 21, None),
            ([], None),
        ):
            with self.subTest(reason=reason, size=len(operations)), \
                    patch.object(sandbox, "start_proxy", side_effect=AssertionError) as start:
                done = self.explore(operations)
                start.assert_not_called()
                self.assertEqual(done["outcome"], "failed")
                if reason:
                    self.assertIn(reason, done["reasons"][0])
                self.assertFalse(done["result"]["browser_started"])
        self.assertEqual(self.control()["runs"], before["runs"])

    def test_reply_steps_do_not_send(self):
        before = self.control()
        reply = [{"action": "send"}, {"action": "replyReceived", "criterion": "c1"}]
        done = self.explore([OPEN, op("fill", "textbox", "Сообщение", value=TITLE),
                             op("value", "textbox", "Сообщение", expected=TITLE), *reply])
        self.assertEqual(done["outcome"], "done", done["reasons"])
        self.assertEqual(self.statuses(done)[-2:], [("send", "ok", None), ("replyReceived", "ok", None)])
        done = self.explore([OPEN, *reply])
        self.assertEqual(self.statuses(done)[1], ("send", "unresolved", "disabled"))
        self.assertEqual(self.control()["runs"], before["runs"])

    def test_hidden_send_is_blocked(self):
        before = self.control()
        done = self.explore([OPEN, op("click", "button", "Скрытая отправка"), op("visible", "button", "Отправить")])
        self.assertEqual((done["outcome"], done["reasons"]), ("blocked", ["страница не готова: send_attempted"]))
        self.assertEqual(self.control()["runs"], before["runs"])

    def test_operation_and_time_limits(self):
        script = Script([op("visible", "button", "Повторить", [{"role": "region", "name": "Первая область"}])] * 19)
        done = self.explore([OPEN, op("visible", "button", "Повторить")], script)
        self.assertEqual(done["outcome"], "failed")
        self.assertIn("предел операций", done["reasons"][0])
        self.assertEqual(len(done["result"]["operations"]), 20)
        self.control(delay=30000)
        with patch.object(research, "TIME_LIMIT", 4), patch.object(research, "GRACE", 0):
            started = time.monotonic()
            done = self.explore([OPEN, op("visible", "button", TITLE, [DIALOGS])])
        self.assertEqual(done["outcome"], "failed")
        self.assertIn("предел времени", done["reasons"][0])
        self.assertLess(time.monotonic() - started, 40)

    def test_program_rejects_raw_messages(self):
        before = self.control()
        environment = sandbox.ENVIRONMENTS["stage"]
        for lines, expected in (
            ([b'{"type":"operation","id":1,"op":{"action":"evaluate","code":"document.cookie"}}',
              b'{"type":"operation","id":2,"op":{"action":"click","target":{"role":"button","name":"\\u041e\\u0442\\u043f'
              b'\\u0440\\u0430\\u0432\\u0438\\u0442\\u044c"}}}',
              b'{"type":"operation","id":3,"op":{"action":"open","url":"https://prod.test"}}',
              b'{"type":"operation","id":4,"op":{"action":"open"}}', b"not json"],
             ["unknown_action", "send_forbidden", "unknown_field", None, "invalid_message"]),
            ([b"x" * (protocol.LIMITS["inputLine"] + 10)], ["too_large"]),
            ([b'{"type":"start","users":[]}'], ["invalid_users"]),
        ):
            with self.subTest(expected):
                ident = "rsh_" + secrets.token_hex(12)
                directory = research.RESEARCHES / ident
                directory.mkdir(parents=True)
                try:
                    sandbox.start_proxy(ident, self.image, environment)
                    sandbox.docker(*sandbox.research_args(ident, self.image, environment))
                    users = registry.create_users(self.conn, directory, "stage", 1)
                    channel = research.Channel(f"qa-{ident}-test")
                    channel.send({"type": "start", "users": users})
                    self.assertEqual(research.answer(channel, time.monotonic() + 60, lambda: None, users)["type"], "ready")
                    seen = []
                    for line in lines:
                        channel.process.stdin.write(line + b"\n")
                        channel.process.stdin.flush()
                        try:
                            message = research.answer(channel, time.monotonic() + 30, lambda: None, users)
                            seen.append(message["reason"] if message["status"] != "ok" else None)
                        except research.Finished as error:
                            seen.append(error.reason.rsplit(": ", 1)[-1])
                    self.assertEqual(seen, expected)
                    started = time.monotonic()
                    channel.close()
                    self.assertLess(time.monotonic() - started, 15)
                finally:
                    self.assertEqual(sandbox.cleanup(ident), [])
                    self.assertEqual(registry.revoke_users(self.conn, directory / "users.json"), [])
        self.assert_clean()
        after = self.control()
        self.assertEqual((after["runs"], after["hosts"].get("prod")), (before["runs"], before["hosts"].get("prod")))


class Access(ResearchCase):
    def background(self, environment="stage", operations=(OPEN,), **kwargs):
        task = self.task(environment)
        result = {}

        def work():
            with db.connect("qa_runner") as conn:
                result["done"] = research.run(conn, task, list(operations), never, lock=lambda: worker.exclusive(conn),
                                              **kwargs)

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 120)
        return task, thread, result

    def wait(self, condition, limit=60):
        deadline = time.monotonic() + limit
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.2)

    def research_of(self, task):
        return self.conn.execute("SELECT id, status, lease_until > clock_timestamp() FROM qa.researches"
                                 " WHERE task_id = %s", (task,)).fetchone()

    def test_waits_for_run_and_leaves_browser(self):
        self.assertTrue(self.conn.execute("SELECT environments.take_stage('run_holder', 'Участник')").fetchone()[0])
        task, thread, result = self.background()
        self.wait(lambda: (self.research_of(task) or (None, None))[1] == "waiting")
        self.assertEqual(self.conn.execute("SELECT kind, object_id, state FROM environments.stage_queue()").fetchall(),
                         [("run", "run_holder", "held"), ("research", task, "waiting")])
        time.sleep(3)
        self.assertEqual(self.research_of(task)[1:], ("waiting", True))
        with db.connect("qa_runner") as other:
            self.assertTrue(other.execute("SELECT pg_try_advisory_lock(hashtext('qa.browser'))").fetchone()[0])
        done = self.explore([OPEN], environment="prod", lock=lambda: worker.exclusive(self.conn))
        self.assertEqual(done["outcome"], "done", done["reasons"])
        self.assertIsNone(self.row(done["id"])[3])
        self.assertEqual(self.research_of(task)[1], "waiting")
        self.assertFalse(self.conn.execute("SELECT environments.take_stage('run_second', 'Участник')").fetchone()[0])
        self.conn.execute("SELECT environments.release_stage('run_holder')")
        thread.join(120)
        self.assertEqual(result["done"]["outcome"], "done", result["done"]["reasons"])
        self.assertEqual(self.conn.execute("SELECT kind, object_id, state FROM environments.stage_queue()").fetchall(),
                         [("run", "run_second", "waiting")])
        self.assert_clean()

    def test_browser_busy(self):
        with db.connect("qa_runner") as other, worker.exclusive(other), \
                patch.object(sandbox, "start_proxy", side_effect=AssertionError):
            done = self.explore([OPEN], lock=lambda: worker.exclusive(self.conn))
        self.assertEqual((done["outcome"], done["reasons"]), ("blocked", ["браузер занят действующим исполнителем"]))

    def test_cancel_while_waiting(self):
        self.conn.execute("SELECT environments.take_stage('run_holder', 'Участник')")
        task, thread, result = self.background()
        self.wait(lambda: (self.research_of(task) or (None, None))[1] == "waiting")
        db.run("postgres", "INSERT INTO qa.cancellations (task_id, actor, reason) VALUES (%s, '{\"id\": \"prt_x\"}', "
                           "'user_cancelled')", (task,))
        thread.join(60)
        self.assertEqual((result["done"]["status"], result["done"]["reasons"]), ("cancelled", ["user_cancelled"]))
        self.assertEqual(self.research_of(task)[1], "cancelled")
        self.assertEqual(self.conn.execute("SELECT kind, object_id, state FROM environments.stage_queue()").fetchall(),
                         [("run", "run_holder", "held")])
        self.assertFalse(result["done"]["result"]["browser_started"])

    def running(self, task):
        row = self.research_of(task)
        return row is not None and self.conn.execute(
            "SELECT count(*) FROM qa.attempt_users WHERE attempt_id = %s AND revoked_at IS NULL", (row[0],)
        ).fetchone() == (1,) and len(docker("ps", "-q", "--filter", f"label={self.label}").splitlines()) == 2

    def test_cancel_and_lease_loss_during_wait_for_program(self):
        self.control(delay=40000)
        slow = [OPEN, op("visible", "button", TITLE, [DIALOGS])]
        task, thread, result = self.background(operations=slow)
        self.wait(lambda: self.running(task))
        time.sleep(8)
        db.run("postgres", "INSERT INTO qa.cancellations (task_id, actor, reason) VALUES (%s, '{\"id\": \"prt_x\"}', "
                           "'user_cancelled')", (task,))
        thread.join(60)
        self.assertEqual(result["done"]["status"], "cancelled")
        self.assertEqual(self.research_of(task)[1], "cancelled")
        self.assert_clean()

        task, thread, result = self.background(operations=slow)
        self.wait(lambda: self.running(task))
        research_id = self.research_of(task)[0]
        db.run("postgres", "UPDATE qa.researches SET lease_until = clock_timestamp() - interval '1 second' WHERE id = %s",
               (research_id,))
        thread.join(60)
        self.assertEqual((result["done"]["status"], result["done"]["written"]), ("lost", False))
        self.assertEqual(self.research_of(task)[1], "running")
        self.assert_clean()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM environments.stage_queue()").fetchone(), (0,))
        for _ in range(2):
            self.assertEqual(research.recover(self.conn), [])
            self.assertEqual(self.row(research_id)[:3], ("finished", "interrupted", ["interrupted"]))

    def test_stage_lease_loss(self):
        self.control(delay=40000)
        task, thread, result = self.background(operations=[OPEN, op("visible", "button", TITLE, [DIALOGS])])
        self.wait(lambda: self.running(task))
        db.run("postgres", "UPDATE environments.stage_requests SET lease_until = clock_timestamp() WHERE object_id = %s",
               (task,))
        thread.join(60)
        self.assertEqual(result["done"]["status"], "lost")
        self.assert_clean()
        self.assertTrue(self.conn.execute("SELECT environments.take_stage('run_after', 'Участник')").fetchone()[0])

    def test_suspended_author(self):
        login = db.create_participant(display_name="Другой")
        account = login[1]
        profile = "prt_" + secrets.token_hex(8)
        db.run("postgres", "INSERT INTO qa.profiles VALUES (%s, %s, 'Другой')", (profile, account))
        task = self.task()
        db.run("postgres", "UPDATE qa.tasks SET author_id = %s WHERE id = %s", (profile, task))
        db.set_state(login[0], "suspend")
        try:
            with self.assertRaises(checks.Blocked):
                research.run(self.conn, task, [OPEN], never)
            self.assertEqual(self.conn.execute("SELECT reason FROM qa.cancellations WHERE task_id = %s", (task,))
                             .fetchone(), ("access_suspended",))
        finally:
            db.set_state(login[0], "revoke")


LONG = "я" * 200


class Commit(ResearchCase):
    def run_with(self, before_finish, environment="stage", profile=None, operations=(OPEN,)):
        task = self.task(environment, profile=profile)
        original = research.finish

        def finish(conn, item, *args, **kwargs):
            before_finish(task, item)
            return original(conn, item, *args, **kwargs)

        with patch.object(research, "finish", finish):
            done = research.run(self.conn, task, list(operations), never)
        self.assert_clean()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM environments.stage_queue() WHERE object_id = %s",
                                           (task,)).fetchone(), (0,))
        return task, done

    def events(self, task):
        return self.conn.execute("SELECT count(*) FROM qa.events WHERE task_id = %s AND type = 'cancel_requested'",
                                 (task,)).fetchone()[0]

    def test_lease_lost_before_commit(self):
        for name, change in (
            ("stage", "UPDATE environments.stage_requests SET lease_until = clock_timestamp() WHERE object_id = %(task)s"),
            ("research", "UPDATE qa.researches SET lease_until = clock_timestamp() WHERE task_id = %(task)s"),
            ("step", "UPDATE qa.tasks SET step = 'generate' WHERE id = %(task)s"),
            ("plan", "UPDATE qa.tasks SET plan_version = NULL WHERE id = %(task)s"),
        ):
            with self.subTest(name):
                task, done = self.run_with(lambda task, item: db.run("postgres", change, {"task": task}))
                self.assertEqual((done["status"], done["written"], done["outcome"]), ("lost", False, None))
                self.assertEqual(self.row(done["id"])[:2], ("running", None))
                self.assertTrue(self.conn.execute("SELECT environments.take_stage('run_next', 'Участник')").fetchone()[0])
                self.conn.execute("SELECT environments.release_stage('run_next')")
                db.run("postgres", "UPDATE qa.researches SET lease_until = clock_timestamp() WHERE id = %s", (done["id"],))
                for _ in range(2):
                    self.assertEqual(research.recover(self.conn), [])
                    self.assertEqual(self.row(done["id"])[:2], ("finished", "interrupted"))
        for environment in ("stage", "prod"):
            with self.subTest(environment):
                task, done = self.run_with(lambda task, item: None, environment)
                self.assertEqual((done["outcome"], done["written"]), ("done", True))

    def test_suspended_before_commit(self):
        login, profile = self.author()
        task, done = self.run_with(lambda task, item: db.set_state(login, "suspend"), profile=profile)
        self.assertEqual((done["status"], done["outcome"], done["reasons"], done["written"]),
                         ("cancelled", None, ["access_suspended"], True))
        self.assertEqual(self.row(done["id"])[:3], ("cancelled", None, ["access_suspended"]))
        self.assertEqual(self.conn.execute("SELECT reason FROM qa.cancellations WHERE task_id = %s", (task,)).fetchall(),
                         [("access_suspended",)])
        self.assertEqual(self.events(task), 1)
        for _ in range(2):
            self.assertEqual(research.recover(self.conn), [])
            self.assertEqual(self.row(done["id"])[0], "cancelled")

    def test_concurrent_cancel_and_suspension(self):
        login, profile = self.author()

        def both(task, item):
            db.run("postgres", "INSERT INTO qa.cancellations (task_id, actor, reason) "
                               "VALUES (%s, '{\"id\": \"prt_x\"}', 'user_cancelled')", (task,))
            db.set_state(login, "suspend")

        task, done = self.run_with(both, profile=profile)
        self.assertEqual((done["status"], done["reasons"]), ("cancelled", ["user_cancelled"]))
        self.assertEqual(self.conn.execute("SELECT reason FROM qa.cancellations WHERE task_id = %s", (task,)).fetchall(),
                         [("user_cancelled",)])
        self.assertEqual(self.events(task), 0)

    def test_suspended_while_waiting_and_running(self):
        self.assertTrue(self.conn.execute("SELECT environments.take_stage('run_holder', 'Участник')").fetchone()[0])
        login, profile = self.author()
        task = self.task(profile=profile)
        result = {}
        thread = threading.Thread(target=lambda: result.update(done=self.run_in_thread(task, [OPEN])), daemon=True)
        thread.start()
        self.wait(lambda: self.status_of(task) == "waiting")
        db.set_state(login, "suspend")
        thread.join(60)
        self.assert_cancelled(task, result["done"])
        self.assertEqual(self.conn.execute("SELECT kind, object_id, state FROM environments.stage_queue()").fetchall(),
                         [("run", "run_holder", "held")])
        self.conn.execute("SELECT environments.release_stage('run_holder')")

        self.control(delay=40000)
        login, profile = self.author()
        task = self.task(profile=profile)
        thread = threading.Thread(target=lambda: result.update(
            done=self.run_in_thread(task, [OPEN, op("visible", "button", TITLE, [DIALOGS])])), daemon=True)
        thread.start()
        self.wait(lambda: self.status_of(task) == "running" and len(
            docker("ps", "-q", "--filter", f"label={self.label}").splitlines()) == 2)
        time.sleep(3)
        db.set_state(login, "suspend")
        thread.join(60)
        self.assert_cancelled(task, result["done"])
        self.assert_clean()

    def run_in_thread(self, task, operations):
        with db.connect("qa_runner") as conn:
            return research.run(conn, task, operations, never)

    def status_of(self, task):
        row = self.conn.execute("SELECT status FROM qa.researches WHERE task_id = %s", (task,)).fetchone()
        return row and row[0]

    def wait(self, condition, limit=60):
        deadline = time.monotonic() + limit
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.2)

    def assert_cancelled(self, task, done):
        self.assertEqual((done["status"], done["reasons"]), ("cancelled", ["access_suspended"]))
        self.assertEqual(self.status_of(task), "cancelled")
        self.assertEqual(self.conn.execute("SELECT reason FROM qa.cancellations WHERE task_id = %s", (task,)).fetchall(),
                         [("access_suspended",)])
        self.assertEqual(self.events(task), 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM environments.stage_queue() WHERE object_id = %s",
                                           (task,)).fetchone(), (0,))

    def test_preparation_failure_releases_stage(self):
        (self.root / "file").write_text("")
        for patcher in (patch.object(sandbox, "ROOT_CA", self.root / "missing.pem"),
                        patch.object(research, "RESEARCHES", self.root / "file" / "researches")):
            with self.subTest(str(patcher.attribute)), patcher, \
                    patch.object(sandbox, "start_proxy", side_effect=AssertionError):
                done = self.explore([OPEN])
                self.assertEqual((done["outcome"], done["written"]), ("blocked", True))
                self.assertTrue(self.conn.execute("SELECT environments.take_stage('run_next', 'Участник')").fetchone()[0])
                self.conn.execute("SELECT environments.release_stage('run_next')")


class Readiness(ResearchCase):
    def test_catalog_scope(self):
        script = Script([op("optionsEqualCatalog", "combobox", "Модель", [{"role": "region"}])],
                        [op("optionsEqualCatalog", "combobox", "Модель", [{"role": "main"}]),
                         op("text", "combobox", "Модель", expected="Авто")])
        done = self.explore([OPEN, op("click", "combobox", "Модель"),
                             op("optionsEqualCatalog", "combobox", "Модель", [{"role": "region", "name": "Нет такой"}])],
                            script)
        self.assertEqual(done["outcome"], "done", done["reasons"])
        self.assertEqual(self.statuses(done)[2:], [
            ("optionsEqualCatalog", "unresolved", "scope_not_found"),
            ("optionsEqualCatalog", "unresolved", "scope_ambiguous"),
            ("optionsEqualCatalog", "ok", None), ("text", "ok", None),
        ])

    def test_conversations_body(self):
        hidden = op("hidden", "button", "Диалог А", [DIALOGS])
        visible = op("visible", "button", "Диалог А", [DIALOGS])
        self.control(seed=["Диалог А"], bodyDelay=3500)
        done = self.explore([OPEN, hidden, visible])
        self.assertEqual(self.statuses(done)[1:], [("hidden", "mismatch", None), ("visible", "ok", None)])
        self.assertEqual([e["page"]["conversations"] for e in done["result"]["operations"]][1:], ["loaded", "loaded"])
        done = self.explore([OPEN, RELOAD, hidden])
        self.assertEqual(self.statuses(done)[2], ("hidden", "mismatch", None))
        self.control(bodyDelay=14000)
        done = self.explore([OPEN, hidden])
        self.assertEqual((done["outcome"], done["reasons"]), ("blocked", ["страница не готова: conversations_timeout"]))
        self.control(bodyDelay=0, conversations="null")
        done = self.explore([OPEN, hidden])
        self.assertEqual((done["outcome"], done["reasons"]), ("blocked", ["страница не готова: conversations_unavailable"]))
        self.control(conversations="ok", seed=[])
        done = self.explore([OPEN, hidden])
        self.assertEqual((done["outcome"], self.statuses(done)[1]), ("done", ("hidden", "ok", None)))

    def test_full_values(self):
        data = DATA | {"long": LONG}
        fill = op("fill", "textbox", "Сообщение", value=LONG)
        value = op("value", "textbox", "Сообщение", expected=LONG)
        done = self.explore([OPEN, fill, value, RELOAD, value], data=data)
        self.assertEqual(self.statuses(done)[2:], [("value", "ok", None), ("reload", "ok", None), ("value", "ok", None)])
        self.assertFalse(any(e["truncated"] for e in done["result"]["operations"]))
        self.control(suffix="ь")
        done = self.explore([OPEN, fill, value, RELOAD, value], data=data)
        last = done["result"]["operations"][-1]
        self.assertEqual((last["status"], last["truncated"], last["observed"]), ("mismatch", True, LONG))
        self.assertEqual(done["result"]["discrepancies"][0]["truncated"], True)
        catalog = [OPEN, op("click", "combobox", "Модель"), op("optionsEqualCatalog", "combobox", "Модель")]
        for label, suffix, status, truncated in ((LONG, "", "ok", False), (LONG + "я", "", "ok", True),
                                                 (LONG, "ь", "mismatch", True)):
            with self.subTest(length=len(label), suffix=suffix):
                self.control(suffix="", longLabel=label, labelSuffix=suffix)
                entry = self.explore(catalog)["result"]["operations"][-1]
                self.assertEqual((entry["status"], entry["truncated"]), (status, truncated))
                self.assertTrue(all(len(item) <= protocol.LIMITS["text"] for item in entry["observed"] + entry["expected"]))


def serve():
    config = json.load(sys.stdin)
    assert config["label"].startswith("codex.qa-2-7.runner.") and config["port"] != 5432
    root = Path(config["root"])
    sandbox.ROOT_CA = root / "cert.pem"
    sandbox.IMAGE_REPOSITORY = sandbox.EGRESS_NETWORK = config["network"]
    sandbox.LABEL = config["label"]
    sandbox.docker = tagged
    catalog.HERE = root
    attempt.ATTEMPTS = root / "attempts"
    research.RESEARCHES = root / "researches"
    addresses = config["addresses"]
    attempt.read_version = research.read_version = (
        lambda opener, url, phase: checks.read_version(opener, addresses[url], phase))
    attempt.wake = research.wake = waker(addresses)
    connect = psycopg.connect
    with patch.object(psycopg, "connect", lambda **kwargs: connect(**(kwargs | {"port": config["port"]}))):
        sys.exit(run_attempt.main())


class Recovery(ResearchCase):
    def launch(self, *args):
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", "from apps.qa.runner.tests.test_research import serve; serve()", *args],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env={**os.environ, "QA_RUNNER_PASSWORD": db.PASSWORDS["qa_runner"]},
        )
        with process.stdin:
            json.dump({"root": str(self.root), "addresses": self.addresses, "network": self.network,
                       "label": self.label, "port": db.STAND["port"]}, process.stdin)
        self.addCleanup(process.stdout.close)
        return process

    def output(self, process, timeout):
        timer = threading.Timer(timeout, process.kill)
        timer.start()
        try:
            text = process.stdout.read()
            process.wait()
        finally:
            timer.cancel()
        return text

    def test_kill_and_recover(self):
        self.control(delay=60000)
        task = self.task()
        path = self.root / "operations.json"
        path.write_text(json.dumps({"operations": [OPEN, op("visible", "button", TITLE, [DIALOGS])]}))
        process = self.launch("research", "--task", task, "--operations", str(path))
        deadline = time.monotonic() + 60
        while not (row := self.conn.execute("SELECT id FROM qa.researches WHERE task_id = %s", (task,)).fetchone()) \
                or self.conn.execute("SELECT count(*) FROM qa.attempt_users WHERE attempt_id = %s", row).fetchone() != (1,) \
                or len(docker("ps", "-q", "--filter", f"label={self.label}").splitlines()) != 2:
            self.assertIsNone(process.poll(), process.poll() is not None and process.stdout.read())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.2)
        time.sleep(3)
        process.send_signal(signal.SIGKILL)
        process.wait(10)
        self.assertEqual(self.row(row[0])[:2], ("running", None))
        self.assertEqual(self.conn.execute("SELECT state FROM environments.stage_queue() WHERE object_id = %s",
                                           (task,)).fetchone(), ("held",))
        self.assertEqual(len(docker("ps", "-aq", "--filter", f"label={self.label}").splitlines()), 2)
        time.sleep(16)
        for _ in range(2):
            recover = self.launch("recover")
            output = self.output(recover, 120)
            self.assertEqual(recover.returncode, 0, output)
            self.assert_clean()
            self.assertEqual(self.row(row[0])[:3], ("finished", "interrupted", ["interrupted"]))
            self.assertEqual(self.conn.execute("SELECT count(*) FROM environments.stage_queue() WHERE object_id = %s",
                                               (task,)).fetchone(), (0,))

    def test_queue_started_before_lease_expiry(self):
        task = self.task()
        with db.connect("qa_runner") as owner:
            item = research.begin(owner, task)
            research.wait_stage(owner, item, threading.Event())
            with owner.transaction():
                owner.execute("UPDATE qa.researches SET status = 'running' WHERE id = %s", (item.id,))
        live = self.task()
        db.run("postgres", "INSERT INTO qa.researches (id, task_id, plan_version, environment, target, status) "
                           "SELECT 'rsh_' || left(md5(%s), 24), id, 1, 'prod', target, 'waiting' FROM qa.tasks "
                           "WHERE id = %s", (live, live))
        live_id = self.conn.execute("SELECT id FROM qa.researches WHERE task_id = %s", (live,)).fetchone()[0]
        process = self.launch("queue")
        self.addCleanup(lambda: process.poll() is None and process.kill())
        self.assertFalse(self.conn.execute("SELECT environments.take_stage('run_next', 'Участник')").fetchone()[0])
        deadline = time.monotonic() + 40
        while self.row(item.id)[0] != "finished":
            self.assertIsNone(process.poll())
            self.assertLess(time.monotonic(), deadline)
            db.run("postgres", "UPDATE qa.researches SET lease_until = clock_timestamp() + interval '15 seconds' "
                               "WHERE id = %s", (live_id,))
            time.sleep(0.5)
        self.assertEqual(self.row(item.id)[:3], ("finished", "interrupted", ["interrupted"]))
        self.assertEqual(self.row(live_id)[0], "waiting")
        self.assertTrue(self.conn.execute("SELECT environments.take_stage('run_next', 'Участник')").fetchone()[0])
        process.terminate()
        self.assertEqual(process.wait(30), 0, self.output(process, 5))
        self.assert_clean()

    def test_cli(self):
        task = self.task("prod")
        path = self.root / "cli.json"
        script = {"operations": [OPEN, op("click", "button", "Повторить")],
                  "clarifications": [[op("click", "button", "Повторить", [{"role": "region", "name": "Вторая область"}])]]}
        path.write_text(json.dumps(script))
        process = self.launch("research", "--task", task, "--operations", str(path))
        output = self.output(process, 180)
        self.assertEqual(process.returncode, 0, output)
        self.assertIn(": done", output)
        self.assertIn("Операций: 3, расхождений: 0, уточнений: 1", output)
        self.assert_clean()
        for content in ("[]", '{"operations": [{"action": "evaluate"}]}', '{"operations": [], "extra": 1}'):
            path.write_text(content)
            process = self.launch("research", "--task", self.task("prod"), "--operations", str(path))
            output = self.output(process, 60)
            self.assertEqual(process.returncode, 1, output)
            self.assertIn("файл операций", output)


class Versions(ResearchCase):
    def test_changed_or_unconfirmed_build(self):
        for observation, outcome in (({"commit": db.sha(), "instance": "stage"}, "replan"),
                                     ({"commit": None, "instance": "stage"}, "blocked"),
                                     ({"error": "нет ответа"}, "blocked")):
            def read(opener, url, phase):
                return {"time": checks.now(), "phase": phase, **observation}

            with self.subTest(outcome=outcome, observation=observation), patch.object(research, "read_version", read), \
                    patch.object(sandbox, "start_proxy", side_effect=AssertionError) as start:
                done = self.explore([OPEN])
                start.assert_not_called()
                self.assertEqual(done["outcome"], outcome)
                self.assertFalse(done["result"]["browser_started"])

    def test_sleeping_environment(self):
        real = research.wake
        with patch.object(research, "wake", lambda opener, url, tick: real(Asleep(opener, 20), url, tick)):
            done = self.explore([OPEN])
        self.assertEqual((done["outcome"], done["reasons"]), ("done", []))
        with patch.object(research, "wake", lambda opener, url, tick: real(Asleep(opener, 60), url, tick)), \
                patch.object(checks, "WAKE_LIMIT", 0), patch.object(sandbox, "start_proxy", side_effect=AssertionError):
            done = self.explore([OPEN])
        self.assertEqual((done["outcome"], done["reasons"]), ("blocked", [verdict.UNAVAILABLE]))

    def test_image_without_program(self):
        task = self.task()
        db.run("postgres", "UPDATE qa.plans SET test_sha = %s WHERE task_id = %s", (self.old_sha, task))
        with patch.object(sandbox, "start_proxy", side_effect=AssertionError) as start:
            done = research.run(self.conn, task, [OPEN], never)
            start.assert_not_called()
        self.assertEqual((done["outcome"], done["reasons"]), ("blocked", ["в образе тестов нет программы исследования"]))
        self.assert_clean()

    def test_registry_changed_same_sha(self):
        task = self.task()
        db.register("registry_admin", "stage", "https://stage.test", CHAT_SHA)
        with patch.object(sandbox, "start_proxy", side_effect=AssertionError) as start:
            done = research.run(self.conn, task, [OPEN], never)
            start.assert_not_called()
        self.assertEqual((done["outcome"], done["reasons"]),
                         ("replan", ["запись среды в реестре изменилась после подтверждения плана"]))
        self.assert_clean()

    def test_instance_changed_during(self):
        reads = []

        def read(opener, url, phase):
            reads.append(phase)
            record = checks.read_version(opener, self.addresses[url], phase)
            return record | {"instance": "restarted"} if len(reads) > 2 else record

        with patch.object(research, "read_version", read):
            done = self.explore([OPEN, RELOAD, RELOAD])
        self.assertEqual((done["outcome"], done["reasons"]),
                         ("replan", ["instance среды изменился: процесс чата перезапускался"]))


if __name__ == "__main__":
    unittest.main()
