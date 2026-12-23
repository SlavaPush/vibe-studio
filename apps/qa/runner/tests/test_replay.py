import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor, wait
from unittest.mock import patch

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from access.tests import test_registry as db
from apps.qa.runner import attempt, catalog, queue, registry, sandbox, verdict, worker
from apps.qa.runner.tests.test_docker import Asleep, DockerCase, docker


class Driver(DockerCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        login, account = db.create_participant(display_name="Участник")
        cls.addClassCleanup(db.set_state, login, "revoke")
        cls.profile = "prt_" + secrets.token_hex(8)
        db.run("postgres", "INSERT INTO qa.profiles VALUES (%s, %s, 'Участник')", (cls.profile, account))
        cls.queue = cls.enterClassContext(db.connect("qa_runner"))
        cls.queue.row_factory = dict_row

    def task(self, scenario, test_sha):
        if test_sha:
            catalog.publish_catalog(self.conn, test_sha, sandbox.find_image(test_sha)[1])
        target = Jsonb(registry.current(self.conn, "prod")[0])
        task, test, run = ("tsk_" + secrets.token_hex(8), "tst_" + secrets.token_hex(8),
                           "run_" + secrets.token_hex(8))
        with db.connect("postgres") as conn, conn.transaction():
            conn.execute("""
                INSERT INTO qa.tasks (id, author_id, author_name, suspension_seq, kind, scenario_id, target,
                                      mode, status, plan_version, test_id, first_run_id)
                VALUES (%s, %s, 'Участник', 0, 'saved', %s, %s, 'none', 'ready', 1, %s, %s)
            """, (task, self.profile, scenario, target, test, run))
            conn.execute("""
                INSERT INTO qa.plans (task_id, version, status, target, test_sha, rules_sha, diff_known, criteria, checks, data)
                SELECT %s, 1, 'approved', %s, test_sha, rules_sha, diff_known, criteria, checks, data
                FROM qa.saved_scenarios WHERE scenario_id = %s
            """, (task, target, scenario))
            conn.execute("""
                INSERT INTO qa.tests (id, task_id, plan_version, scenario_id, status, path, file_sha256, assertions)
                SELECT %s, %s, 1, scenario_id, 'verified', path, file_sha256, assertions
                FROM qa.saved_scenarios WHERE scenario_id = %s
            """, (test, task, scenario))
            self.insert(conn, run, test)
        return test, self.drive(run)

    def insert(self, conn, run, test, source=None, image=None, file_sha256=None):
        target = Jsonb(registry.current(self.conn, "prod")[0])
        conn.execute("""
            INSERT INTO qa.runs (id, task_id, test_id, plan_version, source_run_id, initiator_id, initiator_name,
                                 suspension_seq, target, test_sha, file_sha256, image)
            SELECT %s, t.task_id, t.id, 1, %s, %s, 'Участник', 0, %s, p.test_sha, coalesce(%s, t.file_sha256), %s
            FROM qa.tests t JOIN qa.plans p ON p.task_id = t.task_id AND p.version = t.plan_version
            WHERE t.id = %s
        """, (run, source, self.profile, target, file_sha256, image, test))

    def repeat(self, test, source, image=None, file_sha256=None):
        run = "run_" + secrets.token_hex(8)
        with db.connect("postgres") as conn:
            self.insert(conn, run, test, source, image, file_sha256)
        return self.drive(run)

    def drive(self, run):
        work = queue.claim(self.queue)
        self.assertEqual(work.lease.run_id, run)
        details = []
        while work:
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(worker.execute, self.conn, work)
                while not future.done():
                    self.assertTrue(queue.renew(self.queue, work))
                    wait([future], timeout=1)
            data = future.result()
            details.append((work.scenario, data["result"], [reason["reason"] for reason in data["reasons"]]))
            work = queue.complete(self.queue, work, data)
        for command in (("ps", "-a"), ("volume", "ls"), ("network", "ls")):
            self.assertEqual(docker(*command, "-q", "--filter", f"label={self.label}"), "")
        self.assertEqual(db.run("postgres", "SELECT count(*) FROM access.accounts WHERE state = 'active' AND kind = 'test'"),
                         [(0,)])
        stored = self.conn.execute("""
            SELECT scenario_id, result FROM qa.attempts WHERE run_id = %s ORDER BY lease_no
        """, (run,)).fetchall()
        self.assertEqual(stored, [item[:2] for item in details])
        return self.conn.execute("SELECT conclusion, image, test_sha FROM qa.runs WHERE id = %s", (run,)).fetchone(), details


class Replay(Driver):
    def test_previous_run_after_catalog_update(self):
        test, ((conclusion, image, test_sha), attempts) = self.task("login", self.old_sha)
        self.assertEqual((conclusion, image, test_sha), ("pass", self.old_image, self.old_sha))
        source = self.conn.execute("SELECT id FROM qa.runs WHERE test_id = %s", (test,)).fetchone()[0]
        catalog.publish_catalog(self.conn, self.sha, sandbox.find_image(self.sha)[1])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM qa.saved_scenarios").fetchone(), (len(catalog.SCENARIOS),))

        (conclusion, image, test_sha), attempts = self.repeat(test, source, self.old_image)
        self.assertEqual((conclusion, image, test_sha), ("pass", self.old_image, self.old_sha))
        self.assertEqual([(a[0], a[1]) for a in attempts], [("smoke", "passed"), ("login", "passed")])

        (conclusion, _, _), attempts = self.repeat(test, source, self.image)
        self.assertEqual(conclusion, "blocked")
        self.assertEqual(attempts[0][:2], ("smoke", "blocked"))
        self.assertIn("образ исходного запуска недоступен", " ".join(attempts[0][2]))

        (conclusion, _, _), attempts = self.repeat(test, source, self.old_image, "0" * 64)
        self.assertEqual(conclusion, "blocked")
        self.assertEqual([(a[0], a[1]) for a in attempts], [("smoke", "passed"), ("login", "blocked"), ("login", "blocked")])
        self.assertIn("хеш файла не совпадает с сохранённым", " ".join(attempts[1][2]))
        self.assertEqual(attempts[1][2], attempts[2][2])

    def test_sleeping_environment_keeps_lease(self):
        real, waits = attempt.wake, []

        def wake(opener, url, tick):
            started = time.monotonic()
            result = real(opener if waits else Asleep(opener, 20), url, tick)
            waits.append(time.monotonic() - started)
            return result

        with patch.object(attempt, "wake", wake), patch.object(sandbox, "TIME_LIMIT", 15):
            _, ((conclusion, _, _), attempts) = self.task("smoke", self.sha)
        self.assertGreater(waits[0], 15)
        self.assertEqual((conclusion, [item[:2] for item in attempts]), ("pass", [("smoke", "passed")]))

    def test_missing_image_record(self):
        record = self.root / "images" / self.sha
        files = sandbox.find_image(self.sha)[1]
        catalog.publish_catalog(self.conn, self.sha, files)
        saved = record.read_text()
        record.unlink()
        try:
            _, ((conclusion, _, _), attempts) = self.task("smoke", None)
        finally:
            record.write_text(saved)
        self.assertEqual(conclusion, "blocked")
        self.assertIn("SHA тестов отсутствует в списке разрешённых образов", " ".join(attempts[0][2]))
        self.assertEqual(docker("ps", "-aq", "--filter", f"label={self.label}"), "")


class Retry(Driver):
    broken_session = True

    def test_retry_uses_new_users_and_same_file(self):
        test, ((conclusion, image, _), details) = self.task("login", self.sha)
        self.assertEqual([item[:2] for item in details], [("smoke", "passed"), ("login", "failed"), ("login", "failed")])
        self.assertEqual(conclusion, "blocked")
        run, file_sha256 = self.conn.execute("SELECT id, file_sha256 FROM qa.runs WHERE test_id = %s", (test,)).fetchone()
        first, second = self.queue.execute("""
            SELECT a.id, a.number, a.started_at, a.category, a.assertion_id,
                   array_agg(u.account_id ORDER BY u.account_id) AS users,
                   bool_and(u.revoked_at IS NOT NULL) AS revoked, max(u.revoked_at) AS last_revoked
            FROM qa.attempts a JOIN qa.attempt_users u ON u.attempt_id = a.id
            WHERE a.run_id = %s AND a.scenario_id = 'login' GROUP BY a.id ORDER BY a.number
        """, (run,)).fetchall()
        self.assertEqual([(row["number"], row["category"], row["assertion_id"]) for row in (first, second)],
                         [(1, "assertion", None), (2, "assertion", None)])
        self.assertEqual((len(first["users"]), len(second["users"])), (2, 2))
        self.assertFalse(set(first["users"]) & set(second["users"]))
        self.assertTrue(first["revoked"] and second["revoked"])
        self.assertLessEqual(first["last_revoked"], second["started_at"])
        saved = [json.loads((attempt.ATTEMPTS / row["id"] / "attempt.json").read_bytes()) for row in (first, second)]
        self.assertEqual({(item["file_sha256"], item["image"]["id"]) for item in saved}, {(file_sha256, image)})
        for row in (first, second):
            files = self.conn.execute("SELECT kind, reason FROM qa.evidence WHERE attempt_id = %s", (row["id"],)).fetchall()
            self.assertEqual(set(files), {(kind, None) for kind in ("attempt", "report", "trace", "video")})
        attempts = queue.attempts_of(self.queue, run)
        checks = self.conn.execute("SELECT checks FROM qa.plans p JOIN qa.runs r ON r.task_id = p.task_id WHERE r.id = %s",
                                   (run,)).fetchone()[0]
        self.assertEqual(verdict.results(checks, attempts, finished=True, present={"smoke", "login"},
                                         blocking=["smoke", "login"])[1],
                         {"scenario_id": "login", "result": "blocked", "category": "unknown", "flaky": False,
                          "reasons": ["Тест не пройден.", verdict.NO_ASSERTION]})
