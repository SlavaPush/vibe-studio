import hashlib
import json
import secrets
import subprocess
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from psycopg.types.json import Jsonb

from access.tests import test_registry as db
from apps.qa.runner import agent, checks, registry, sandbox, steps, worker
from apps.qa.runner.tests import test_research as base
from apps.qa.runner.tests.test_docker import TESTS, docker, waker

IMAGE = "sha256:" + "f" * 64
GATEWAY = """
require('http').createServer((request, response) => {
  request.resume().on('end', () => response.end(JSON.stringify({
    method: request.method, path: request.url,
    token: /^Bearer [\\w-]{43}$/.test(request.headers.authorization) })))
}).listen(8005)
"""
SOURCE = "await page.getByText('старый').click()\n"


class Arguments(unittest.TestCase):
    def test_container(self):
        args = sandbox.agent_args("agr_id", IMAGE, sandbox.ENVIRONMENTS["stage"])
        for flag, expected in (
            ("--network", "qa-agr_id"), ("--cap-drop", "ALL"), ("--user", "1001:1001"), ("--pull", "never"),
            ("--memory", "3g"), ("--pids-limit", "512"), ("--log-driver", "none"), ("--label", f"{sandbox.LABEL}=agr_id"),
        ):
            self.assertEqual(args[args.index(flag) + 1], expected)
        self.assertTrue({"--read-only", "-i", "--init", "no-new-privileges"} <= set(args))
        self.assertFalse({"-t", "--entrypoint", "-v", "-p", "--privileged", "--env-file"} & set(args))
        self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--mount"],
                         [f"type=bind,source={sandbox.ROOT_CA},target=/rootCA.pem,readonly"])
        self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--env"], [
            "HOME=/tmp", "TMPDIR=/tmp", "BASE_URL=https://stage.test", "PROXY_SERVER=http://proxy:3128",
            "ANTHROPIC_BASE_URL=http://proxy:8080", "ANTHROPIC_AUTH_TOKEN", "NODE_EXTRA_CA_CERTS=/rootCA.pem",
        ])
        self.assertEqual(args[-1], IMAGE)
        args = sandbox.agent_args("agr_id", IMAGE, sandbox.ENVIRONMENTS["stage"], "openai")
        self.assertIn("OPENAI_BASE_URL=http://proxy:8080", args)
        self.assertIn("OPENAI_API_KEY", args)
        self.assertFalse(any("ANTHROPIC" in arg for arg in args))

    def test_gateway_address(self):
        stage = sandbox.ENVIRONMENTS["stage"]
        self.assertFalse(any("GATEWAY" in arg for arg in sandbox.proxy_args("id", IMAGE, stage)))
        args = sandbox.proxy_args("id", IMAGE, stage, "host.docker.internal:8005")
        self.assertIn("GATEWAY=host.docker.internal:8005", args)
        self.assertFalse(any("target=/gateway" in arg for arg in args))
        args = sandbox.proxy_args("id", IMAGE, stage, "/run/qa-gateway/gateway.sock")
        self.assertIn("GATEWAY=/gateway/gateway.sock", args)
        self.assertIn("type=bind,source=/run/qa-gateway,target=/gateway,readonly", args)

    def test_old_pipeline_stops_with_agents(self):
        with patch.object(checks, "TEST_AUTHOR", "agents"), patch.object(steps, "claim", side_effect=["шаг", None]):
            self.assertEqual(worker.claim_research(None), ("шаг", None))
            self.assertIsNone(worker.claim_research(None))

    def test_error_category(self):
        cases = (
            ("Error: expect(locator).toHaveValue(expected) failed\n\nLocator: getByRole('textbox')\n"
             "Expected: \"a\"\nReceived: \"b\"\nTimeout: 5000ms", "assertion"),
            ("Error: expect(received).toHaveLength(expected)\n\nExpected length: 4500\nReceived length: 4000", "assertion"),
            ("Error: expect(locator).toBeVisible() failed\n\nLocator: getByText('x')\nExpected: visible\n"
             "Error: element(s) not found", "test"),
            ("TimeoutError: locator.click: Timeout 5000ms exceeded.\nCall log:\n  - waiting for getByText('x')", "test"),
            ("Error: locator.click: Error: strict mode violation: getByRole('button') resolved to 3 elements", "test"),
            ("ReferenceError: value is not defined", "unknown"),
        )
        for message, category in cases:
            with self.subTest(message.splitlines()[0]):
                details = checks.failure_details({"status": "failed", "error": {"message": message}}, {})
                self.assertEqual(details["category"], category)
        details = checks.failure_details({"status": "failed", "error": {"message": cases[1][0]}}, {})
        self.assertEqual((details["expected"], details["actual"]), ("4500", "4000"))
        details = checks.failure_details({"status": "timedOut", "error": {"message": "Test timeout of 60000ms exceeded."}}, {})
        self.assertEqual(details["category"], "test")


class AgentCase(base.ResearchCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        def read(opener, url, phase):
            return checks.read_version(opener, cls.addresses[url], phase)

        cls.enterClassContext(patch.multiple(agent, read_version=read, wake=waker(cls.addresses), AGENTS=cls.root / "agents",
                                             STAGE_POLL=0.2))
        cls.enterClassContext(patch.object(sandbox, "GATEWAY", "gateway:8005"))
        cls.start("--network-alias", "gateway", "node:24-alpine", "node", "-e", GATEWAY)
        name = f"{sandbox.IMAGE_REPOSITORY}-agent:{cls.sha}"
        recipe = f"FROM {sandbox.IMAGE_REPOSITORY}:{cls.sha}\nCOPY agent.mjs ./\nCOPY check.mjs ./agent/\nENTRYPOINT [\"node\", \"agent.mjs\"]\n"
        subprocess.run(["docker", "build", "--network=none", "--pull=false", "--quiet", "-t", name, "-f", "-", TESTS],
                       input=recipe, text=True, check=True, stdout=subprocess.DEVNULL)
        cls.addClassCleanup(docker, "image", "rm", name)
        (Path(cls.root) / "images" / f"{cls.sha}.agent").write_text(docker("image", "inspect", "--format", "{{.Id}}", name))

    def live(self, mode, environment="prod", profile=None):
        task = self.task(environment, {"mode": mode}, profile)
        db.run("postgres", "UPDATE qa.tasks SET mode = 'live' WHERE id = %s", (task,))
        db.run("postgres", "UPDATE qa.plans SET checks = %s WHERE task_id = %s",
               (Jsonb([{"scenario_id": task, "selection": "required", "reason": "Новый тест.", "has_test": False}]), task))
        return task

    def state(self, task):
        return self.conn.execute("SELECT status, step, reason FROM qa.tasks WHERE id = %s", (task,)).fetchone()

    def saved_test(self, task):
        return self.conn.execute("""
            SELECT status, structure_ok, review_ok, review_reason FROM qa.tests WHERE task_id = %s
            ORDER BY created_at DESC LIMIT 1
        """, (task,)).fetchone()

    def events(self, task):
        return [row[0] for row in self.conn.execute(
            "SELECT concat_ws(' ', type, status) FROM qa.events WHERE task_id = %s ORDER BY seq", (task,))]

    def retry(self, task):
        db.run("postgres", "UPDATE qa.tasks SET status = 'generating', step = 'generate', reason = NULL, test_id = NULL"
                           " WHERE id = %s", (task,))

    def step(self, task):
        db.run("postgres", "UPDATE qa.tasks SET updated_at = '2020-01-01' WHERE id = %s", (task,))
        item = steps.claim(self.conn)
        self.assertTrue(item is None or item.task_id == task)
        if item:
            worker.explore(self.conn, item, None)
            self.assert_clean()
        return item

    def set_mode(self, task, mode, **data):
        db.run("postgres", "UPDATE qa.plans SET data = %s WHERE task_id = %s", (Jsonb({"mode": mode} | data), task))

    def switched(self, task, kind):
        main, spare = self.conn.execute("""
            SELECT id, provider, model, fallback_of, status, outcome, run_id FROM qa.agent_runs
            WHERE task_id = %s AND kind = %s ORDER BY created_at
        """, (task, kind)).fetchall()
        self.assertEqual(main[1:6], ("anthropic", "claude-sonnet-5-6", None, "finished", "provider_error"))
        self.assertEqual(spare[1:5], ("openai", "gpt-6.2-sol", main[0], "finished"))
        self.assertEqual(main[6], spare[6])
        self.assertEqual(self.conn.execute(
            "SELECT count(DISTINCT account_id) FROM qa.attempt_users WHERE attempt_id = ANY(%s)", ([main[0], spare[0]],)
        ).fetchone(), (2,))
        self.assertEqual(self.conn.execute(
            "SELECT plan_md, test_id, diff, summary FROM qa.agent_runs WHERE id = %s", (main[0],)).fetchone(), (None,) * 4)
        return main[0], spare[0]

    def execute(self, task, kind="planner", run_id=None, extra=None, **kwargs):
        done = agent.execute(self.conn, agent.begin(self.conn, task, kind, run_id, extra), **kwargs)
        self.assert_clean()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM environments.stage_queue()").fetchone(), (0,))
        self.assertFalse(list(agent.AGENTS.glob("*/result.json")))
        return done

    def saved(self, ident):
        return self.conn.execute("""
            SELECT status, outcome, turns, cost_usd, token_sha256, lease_until, finished_at IS NOT NULL
            FROM qa.agent_runs WHERE id = %s
        """, (ident,)).fetchone()

    def test_planner_and_isolation(self):
        for environment in ("stage", "prod"):
            with self.subTest(environment):
                done = self.execute(self.live("inspect", environment))
                self.assertEqual((done["status"], done["outcome"], done["reason"]), ("finished", "done", None))
                self.assertEqual(json.loads(done["plan_md"]), {
                    "uid": 1001, "readonly": True, "capabilities": True, "secrets": ["ANTHROPIC_AUTH_TOKEN"], "files": [],
                    "gateway": {"method": "POST", "path": "/v1/messages", "token": True},
                    "proxy": [200, 403, 403], "direct": [False] * 4, "users": 1,
                    "criteria": [{key: value for key, value in base.CRITERIA[0].items() if key != "source"}],
                    "keys": ["criteria", "data", "kind", "users"],
                })
                self.assertEqual(self.saved(done["id"]), ("finished", "done", 3, 0, None, None, True))
                self.assertEqual(self.conn.execute("SELECT plan_md FROM qa.agent_runs WHERE id = %s", (done["id"],)).fetchone(),
                                 (done["plan_md"],))

    def test_bad_results(self):
        for mode, outcome, reason in (
            ("login", "failed", "данные входа"), ("password", "failed", "данные входа"),
            ("key", "failed", "проверку безопасности"), ("large", "failed", "64 КиБ"), ("empty", "failed", "пуст"),
            ("unknown", "failed", "неверный результат"), ("silent", "failed", "без результата"),
            ("provider", "provider_error", "overloaded"), ("reason", "failed", "Скрыто"),
        ):
            with self.subTest(mode):
                done = self.execute(self.live(mode))
                self.assertEqual((done["outcome"], done["plan_md"]), (outcome, None))
                self.assertIn(reason, done["reason"])
                task = self.conn.execute("SELECT task_id FROM qa.agent_runs WHERE id = %s", (done["id"],)).fetchone()[0]
                self.assertEqual(self.state(task), ("failed", "research", agent.FAILURES[outcome]))

    def test_fallback_repeats_every_step(self):
        for environment in ("stage", "prod"):
            with self.subTest(environment):
                task = self.live("provider", environment)
                self.set_mode(task, "provider", fallback="inspect")
                done = self.execute(task)
                self.assertEqual((done["id"], done["outcome"]), (self.switched(task, "planner")[1], "done"))
                seen = json.loads(done["plan_md"])
                self.assertEqual((seen["secrets"], seen["gateway"]), (
                    ["OPENAI_API_KEY"], {"method": "POST", "path": "/v1/responses", "token": True}))
                self.assertEqual((seen["users"], seen["keys"]), (1, ["criteria", "data", "kind", "users"]))
                self.assertEqual(self.state(task), ("generating", "generate", None))
                self.assertEqual(self.events(task), [
                    "agent_changed waiting", "agent_changed running", "agent_changed finished", "agent_changed waiting",
                    "agent_changed running", "agent_changed finished", "task_changed generating"])
        self.set_mode(task, "provider", fallback="generate")
        done = self.execute(task, "generator")
        self.switched(task, "generator")
        self.assertEqual((done["outcome"], self.state(task)), ("done", ("generating", "verify", None)))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM qa.tests WHERE task_id = %s", (task,)).fetchone(), (1,))
        run_id = self.finished_run(task)
        self.set_mode(task, "provider", fallback="heal")
        done = self.execute(task, "healer", run_id, {"error": "нет кнопки"})
        self.switched(task, "healer")
        self.assertEqual((done["outcome"], done["summary"]), ("done", "Исправлен локатор: нет кнопки"))

    def test_fallback_only_after_provider_error(self):
        task = self.live("provider")
        self.assertEqual(self.execute(task)["outcome"], "provider_error")
        self.switched(task, "planner")
        self.assertEqual(self.state(task), ("failed", "research", "model_unavailable"))
        for mode in ("reason", "silent"):
            task = self.live(mode)
            self.execute(task)
            self.assertEqual(self.conn.execute("SELECT count(*) FROM qa.agent_runs WHERE task_id = %s", (task,)).fetchone(), (1,))

        for detail, count in (("HTTP 400: invalid_request_error", 1), ("HTTP 404: not_found_error", 2)):
            with self.subTest(detail):
                task = self.live("provider")
                item = agent.begin(self.conn, task, "planner")
                self.conn.execute("""
                    INSERT INTO qa.model_calls (task_id, task_version, participant_id, purpose, agent_run_id, provider, model,
                                                price_version, input_price, cached_price, output_price, state, finished_at,
                                                reason, detail)
                    VALUES (%s, 1, %s, 'planner', %s, 'anthropic', 'm', 'x', 1, 1, 1, 'failed', now(), 'request_rejected', %s)
                """, (task, self.profile, item.id, detail))
                agent.execute(self.conn, item)
                self.assert_clean()
                self.assertEqual(self.conn.execute("SELECT count(*) FROM qa.agent_runs WHERE task_id = %s", (task,)).fetchone(),
                                 (count,))
                self.assertEqual(self.state(task)[2], "agent_failed" if count == 1 else "model_unavailable")

    def test_stopped_fallback_releases_everything(self):
        task, stop = self.live("provider", "stage"), threading.Event()
        create = registry.create_users

        def users(conn, directory, *args):
            found = create(conn, directory, *args)
            if self.conn.execute("SELECT 1 FROM qa.agent_runs WHERE id = %s AND fallback_of IS NOT NULL",
                                 (directory.name,)).fetchone():
                stop.set()
            return found

        with patch.object(registry, "create_users", users):
            done = self.execute(task, stop=stop)
        self.assertEqual(done["outcome"], "interrupted")
        self.switched(task, "planner")
        self.assertEqual(self.state(task), ("failed", "research", "agent_interrupted"))

    def test_timeout_leaves_nothing(self):
        task = self.live("hang", "stage")
        with patch.object(agent, "TIME_LIMIT", 5):
            done = self.execute(task)
        self.assertEqual(self.state(task), ("failed", "research", "agent_timeout"))
        self.assertEqual((done["status"], done["outcome"]), ("finished", "timeout"))
        self.assertIn("предел 5 секунд", done["reason"])
        self.assertEqual(self.saved(done["id"])[4:], (None, None, True))

    def during(self, task, action):
        def wait():
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if db.run("postgres", "SELECT 1 FROM qa.attempt_users u JOIN qa.agent_runs a ON a.id = u.attempt_id"
                                      " WHERE a.task_id = %s", (task,)):
                    return action()
                time.sleep(0.1)
        thread = threading.Thread(target=wait, daemon=True)
        thread.start()
        self.addCleanup(thread.join)

    def test_cancel_and_stop(self):
        task = self.live("hang", "stage")
        self.during(task, lambda: db.run(
            "postgres", "INSERT INTO qa.cancellations (task_id, actor, reason) VALUES (%s, %s, 'user_cancelled')",
            (task, Jsonb({"id": self.profile, "display_name": "Автор"}))))
        done = self.execute(task)
        self.assertEqual((done["status"], done["outcome"], done["reason"]), ("cancelled", None, "user_cancelled"))
        task, stop = self.live("hang"), threading.Event()
        self.during(task, stop.set)
        done = self.execute(task, stop=stop)
        self.assertEqual((done["status"], done["outcome"]), ("finished", "interrupted"))
        self.assertEqual(self.state(task), ("failed", "research", "agent_interrupted"))

    def test_lost_access_cancels_agent(self):
        login, profile = self.author()
        task = self.live("hang", "stage", profile)
        self.during(task, lambda: db.set_state(login, "suspend"))
        done = self.execute(task)
        self.assertEqual((done["status"], done["outcome"], done["reason"]), ("cancelled", None, "access_suspended"))

    def test_steps_of_task(self):
        task = self.live("plan")
        self.assertEqual(self.step(task).kind, "planner")
        self.assertEqual(self.state(task), ("generating", "generate", None))
        self.set_mode(task, "generate")
        self.assertEqual(self.step(task).kind, "generator")
        self.assertEqual(self.state(task), ("generating", "verify", None))
        self.assertIsInstance(self.step(task), steps.Check)
        self.assertEqual(self.state(task), ("failed", "verify", "test_rejected"))
        status, structure, review, reason = self.saved_test(task)
        self.assertEqual((status, structure, review), ("rejected", False, None))
        self.assertIn("forbidden_modifier, строка 1. Модификатор запрещён.", reason)
        self.assertEqual(self.conn.execute(
            "SELECT outcome, test_id, reason FROM qa.agent_runs WHERE task_id = %s AND kind = 'generator'", (task,)
        ).fetchone(), ("rejected", None, reason))

        self.retry(task)
        self.assertEqual(self.step(task).input["rejection"], reason)
        self.assertIsInstance(self.step(task), steps.Check)
        self.assertEqual(self.state(task), ("generating", "start", None))
        self.assertEqual(self.saved_test(task), ("verified", True, True, "agent_check"))
        content, path = self.conn.execute("""
            SELECT convert_from(x.content, 'UTF8'), x.path FROM qa.tests x JOIN qa.tasks t ON t.test_id = x.id WHERE t.id = %s
        """, (task,)).fetchone()
        self.assertEqual((content, path), (f"// # План {reason}\n", f"tests/{task}.generated.users.ts"))
        self.assertEqual(self.events(task), [
            "agent_changed waiting", "agent_changed running", "agent_changed finished", "task_changed generating",
            "agent_changed waiting", "agent_changed running", "test_changed generated", "agent_changed finished",
            "task_changed generating", "test_changed rejected", "agent_changed finished", "task_changed failed",
            "agent_changed waiting", "agent_changed running", "test_changed generated", "agent_changed finished",
            "task_changed generating", "test_changed verified", "task_changed generating",
        ])
        self.assertIsNone(self.conn.execute("SELECT 1 FROM qa.model_calls WHERE task_id = %s", (task,)).fetchone())

    def test_failed_file_check(self):
        task = self.live("plan")
        self.step(task)
        self.set_mode(task, "generate")
        self.step(task)
        with patch.object(sandbox, "check_file", side_effect=checks.Blocked("сбой")):
            self.step(task)
        self.assertEqual(self.state(task), ("failed", "verify", "check_unavailable"))
        self.assertEqual(self.saved_test(task)[0], "generated")
        image = sandbox.find_agent_image(self.sha)
        with self.assertRaisesRegex(checks.Blocked, "завершилась сбоем|не выполнена"):
            sandbox.check_file("tst_broken", image, "сбой".encode())
        self.assert_clean()
        db.run("postgres", "UPDATE qa.tasks SET status = 'generating', reason = NULL WHERE id = %s", (task,))
        with patch.object(steps.files, "scan", side_effect=steps.files.Refused("unsafe")):
            self.step(task)
        self.assertEqual(self.saved_test(task)[3], steps.UNSAFE)

    def test_cancelled_check_changes_nothing(self):
        task = self.live("plan")
        self.step(task)
        self.set_mode(task, "generate")
        self.step(task)
        db.run("postgres", "UPDATE qa.tasks SET updated_at = '2020-01-01' WHERE id = %s", (task,))
        item = steps.claim(self.conn)
        db.run("postgres", "INSERT INTO qa.cancellations (task_id, actor, reason) VALUES (%s, %s, 'user_cancelled')",
               (task, Jsonb({"id": self.profile, "display_name": "Автор"})))
        worker.explore(self.conn, item, None)
        self.assertEqual((self.state(task), self.saved_test(task)[0]), (("generating", "verify", None), "generated"))

    def test_refused_start_and_changed_environment(self):
        for change, reason in (("mock", "model_configuration"), ("paid", "paid_operations_stopped"),
                               ("plan", "agent_failed")):
            with self.subTest(reason):
                task = self.live("plan")
                if change == "mock":
                    db.run("postgres", "UPDATE qa.tasks SET mode = 'mock' WHERE id = %s", (task,))
                if change == "plan":
                    db.run("postgres", "UPDATE qa.tasks SET step = 'generate' WHERE id = %s", (task,))
                with patch.object(agent, "paid", return_value=change != "paid"):
                    self.assertIsNone(self.step(task))
                self.assertEqual(self.state(task)[::2], ("failed", reason))
        task = self.live("plan")
        current, url = registry.current(self.conn, "prod")
        with patch.object(registry, "current", return_value=(current | {"version_no": current["version_no"] + 1}, url)):
            self.step(task)
        self.assertEqual(self.state(task), ("planning", "plan", None))
        self.assertEqual(self.conn.execute("SELECT status FROM qa.plans WHERE task_id = %s", (task,)).fetchone(),
                         ("superseded",))

    def test_recovery(self):
        task = self.live("hang", "stage")
        item = agent.begin(self.conn, task, "planner")
        item.directory.mkdir(parents=True)
        self.assertTrue(agent.renew(self.conn, item))
        db.run("postgres", "UPDATE qa.agent_runs SET status = 'running', started_at = now(), token_sha256 = %s WHERE id = %s",
               (hashlib.sha256(b"x").hexdigest(), item.id))
        image = sandbox.find_agent_image(self.sha)
        sandbox.start_proxy(item.id, image, sandbox.ENVIRONMENTS["stage"], sandbox.GATEWAY)
        registry.create_users(self.conn, item.directory, "stage", 1, item)
        self.assertEqual(agent.recover(self.conn), [])
        self.assertEqual(self.saved(item.id)[0], "running")
        with self.assertRaisesRegex(checks.Blocked, "незавершённый запуск"):
            agent.begin(self.conn, task, "planner")
        db.run("postgres", "UPDATE qa.agent_runs SET lease_until = clock_timestamp() WHERE id = %s", (item.id,))
        self.assertEqual(agent.recover(self.conn), [])
        self.assertEqual(self.saved(item.id), ("finished", "interrupted", None, 0, None, None, True))
        self.assert_clean()
        self.assertEqual(self.state(task), ("failed", "research", "agent_interrupted"))
        with self.assertRaises(agent.Lost):
            agent.renew(self.conn, item)

    def test_generator_and_healer(self):
        task = self.live("plan")
        with self.assertRaisesRegex(checks.Blocked, "не ожидает"):
            agent.begin(self.conn, task, "generator")
        self.assertEqual(self.execute(task)["plan_md"], "# План")
        self.set_mode(task, "generate")
        done = self.execute(task, "generator")
        self.assertEqual((done["outcome"], done["test"]), ("done", "// # План test.skip\n"))
        self.assertEqual(done["test_path"], f"tests/{task}.generated.users.ts")

        run_id = self.finished_run(task)
        for run, extra, reason in ((None, {}, "только для healer"), (run_id, {}, "описание ошибки"),
                                   ("run_missing", {"error": "x"}, "нет завершённого запуска")):
            with self.subTest(reason), self.assertRaisesRegex(checks.Blocked, reason):
                agent.begin(self.conn, task, "healer", run, extra)
        self.set_mode(task, "heal")
        done = self.execute(task, "healer", run_id, {"error": "нет кнопки"})
        self.assertEqual((done["outcome"], done["summary"]), ("done", "Исправлен локатор: нет кнопки"))
        self.assertIn("-await page.getByText('старый')", done["diff"])
        self.assertIn("+await page.getByText('новый')", done["diff"])
        self.set_mode(task, "keep")
        done = self.execute(task, "healer", run_id, {"error": "нет кнопки"})
        self.assertEqual((done["outcome"], done["diff"], done["test"]), ("unchanged", None, None))
        self.assertEqual(done["summary"], "Продукт не соответствует критерию.")

    def finished_run(self, task):
        test, run_id, research_id = "tst_" + secrets.token_hex(8), "run_" + secrets.token_hex(8), "rsh_" + secrets.token_hex(12)
        path, digest = f"tests/{test}.generated.users.ts", hashlib.sha256(SOURCE.encode()).hexdigest()
        with db.connect("postgres") as conn, conn.transaction():
            conn.execute("""
                INSERT INTO qa.researches (id, task_id, plan_version, environment, target, status, outcome, finished_at, lease_until)
                SELECT %s, id, 1, 'prod', target, 'finished', 'done', now(), NULL FROM qa.tasks WHERE id = %s
            """, (research_id, task))
            conn.execute("""
                INSERT INTO qa.tests (id, task_id, plan_version, scenario_id, status, path, file_sha256, assertions,
                                      structure_ok, review_ok, checked_at, content, research_id)
                VALUES (%s, %s, 1, %s, 'generated', %s, %s, '[]', NULL, NULL, NULL, %s, %s)
            """, (test, task, test, path, digest, SOURCE.encode(), research_id))
            conn.execute("""
                INSERT INTO qa.runs (id, task_id, test_id, plan_version, initiator_id, initiator_name, suspension_seq,
                                     target, test_sha, file_sha256, status, conclusion, finished_at)
                SELECT %s, id, %s, 1, author_id, author_name, 0, target, %s, %s, 'finished', 'fail', now()
                FROM qa.tasks WHERE id = %s
            """, (run_id, test, self.sha, digest, task))
            conn.execute("UPDATE qa.tasks SET status = 'ready', step = NULL, test_id = %s, first_run_id = %s WHERE id = %s",
                         (test, run_id, task))
        return run_id

    def test_not_started(self):
        task = self.live("plan")
        with patch.object(sandbox, "GATEWAY", None), self.assertRaisesRegex(checks.Blocked, "QA_GATEWAY"):
            agent.begin(self.conn, task, "planner")
        db.run("postgres", "UPDATE access.settings SET paid_allowed = false")
        try:
            with self.assertRaisesRegex(checks.Blocked, "платные операции"):
                agent.begin(self.conn, task, "planner")
        finally:
            db.run("postgres", "UPDATE access.settings SET paid_allowed = true")
        db.run("postgres", "UPDATE qa.tasks SET mode = 'mock' WHERE id = %s", (task,))
        with self.assertRaisesRegex(checks.Blocked, "mock"):
            agent.begin(self.conn, task, "planner")
        login, profile = self.author()
        revoked = self.live("plan", profile=profile)
        db.set_state(login, "revoke")
        with self.assertRaisesRegex(checks.Blocked, "отменена"):
            agent.begin(self.conn, revoked, "planner")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM qa.agent_runs WHERE task_id = ANY(%s)",
                                           ([task, revoked],)).fetchone(), (0,))

    def test_changed_version_and_missing_image(self):
        with patch.object(sandbox, "start_proxy", side_effect=AssertionError) as start:
            with patch.object(agent, "read_version", return_value={"commit": "0" * 40}):
                done = self.execute(self.live("plan"))
            self.assertEqual(done["outcome"], "failed")
            self.assertIn("commit среды", done["reason"])
            with patch.object(sandbox, "find_agent_image", side_effect=checks.Blocked("нет образа агента")):
                done = self.execute(self.live("plan"))
            self.assertEqual((done["outcome"], done["reason"]), ("failed", "нет образа агента"))
            start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
