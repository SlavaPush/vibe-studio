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
from apps.qa.runner import agent, checks, registry, sandbox, worker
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
        with patch.object(checks, "TEST_AUTHOR", "agents"):
            self.assertIsNone(worker.claim_research(None))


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
        recipe = f"FROM {sandbox.IMAGE_REPOSITORY}:{cls.sha}\nCOPY agent.mjs ./\nENTRYPOINT [\"node\", \"agent.mjs\"]\n"
        subprocess.run(["docker", "build", "--network=none", "--pull=false", "--quiet", "-t", name, "-f", "-", TESTS],
                       input=recipe, text=True, check=True, stdout=subprocess.DEVNULL)
        cls.addClassCleanup(docker, "image", "rm", name)
        (Path(cls.root) / "images" / f"{cls.sha}.agent").write_text(docker("image", "inspect", "--format", "{{.Id}}", name))

    def live(self, mode, environment="prod", profile=None):
        task = self.task(environment, {"mode": mode}, profile)
        db.run("postgres", "UPDATE qa.tasks SET mode = 'live' WHERE id = %s", (task,))
        return task

    def set_mode(self, task, mode):
        db.run("postgres", "UPDATE qa.plans SET data = %s WHERE task_id = %s", (Jsonb({"mode": mode}), task))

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

    def test_timeout_leaves_nothing(self):
        with patch.object(agent, "TIME_LIMIT", 5):
            done = self.execute(self.live("hang", "stage"))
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
        with self.assertRaises(agent.Lost):
            agent.renew(self.conn, item)

    def test_generator_and_healer(self):
        task = self.live("plan")
        with self.assertRaisesRegex(checks.Blocked, "нет плана"):
            agent.begin(self.conn, task, "generator")
        self.assertEqual(self.execute(task)["plan_md"], "# План")
        self.set_mode(task, "generate")
        done = self.execute(task, "generator", extra={"rejection": "лишний импорт"})
        self.assertEqual((done["outcome"], done["test"]), ("done", "// # План лишний импорт\n"))
        self.assertRegex(done["test_path"], r"^tests/tst_[0-9a-f]{24}\.generated\.users\.ts$")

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
