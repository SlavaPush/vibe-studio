import json
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import psycopg
from psycopg.types.json import Jsonb

from access.tests import test_registry as db
from apps.qa.runner import attempt, catalog, checks, registry, sandbox
from apps.qa.runner.tests.test_docker import DockerCase, ROOT, docker, tagged, waker
from infra.local import run_attempt


def serve():
    config = json.load(sys.stdin)
    root = Path(config["root"])
    addresses = config["addresses"]
    port = config["port"]
    assert port != 5432 and config["label"].startswith("codex.qa-2-7.runner.")
    assert config["network"].startswith("codex-qa-2-7-")
    sandbox.ROOT_CA = root / "cert.pem"
    sandbox.IMAGE_REPOSITORY = sandbox.EGRESS_NETWORK = config["network"]
    sandbox.LABEL = config["label"]
    sandbox.docker = tagged
    catalog.HERE = root
    attempt.ATTEMPTS = root / "attempts"
    attempt.read_version = lambda opener, url, phase: checks.read_version(opener, addresses[url], phase)
    attempt.wake = waker(addresses)
    connect = psycopg.connect
    with patch.object(psycopg, "connect", lambda **kwargs: connect(**(kwargs | {"port": port}))):
        sys.exit(run_attempt.main())


class QueueProcess(DockerCase):
    login_delay = 12000

    def enqueue(self, scenario="login"):
        login, account = db.create_participant(display_name="Участник")
        self.addCleanup(db.set_state, login, "revoke")
        key = secrets.token_hex(8)
        profile, task, test, run = (prefix + key for prefix in ("prt_", "tsk_", "tst_", "run_"))
        catalog.publish_catalog(self.conn, self.sha, sandbox.find_image(self.sha)[1])
        target = Jsonb(registry.current(self.conn, "stage")[0])
        with db.connect("postgres") as conn, conn.transaction():
            conn.execute("INSERT INTO qa.profiles VALUES (%s, %s, 'Участник')", (profile, account))
            conn.execute("""
                INSERT INTO qa.tasks (id, author_id, author_name, suspension_seq, kind, scenario_id, target,
                                      mode, status, plan_version, test_id, first_run_id)
                VALUES (%s, %s, 'Участник', 0, 'saved', %s, %s, 'none', 'ready', 1, %s, %s)
            """, (task, profile, scenario, target, test, run))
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
            conn.execute("""
                INSERT INTO qa.runs (id, task_id, test_id, plan_version, initiator_id, initiator_name,
                                     suspension_seq, target, test_sha, file_sha256)
                SELECT %s, %s, %s, 1, %s, 'Участник', 0, %s, test_sha, file_sha256
                FROM qa.saved_scenarios WHERE scenario_id = %s
            """, (run, task, test, profile, target, scenario))
        return run, login

    def launch(self):
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", "from apps.qa.runner.tests.test_process import serve; serve()", "queue"],
            cwd=ROOT, stdin=subprocess.PIPE, text=True,
            env={**os.environ, "QA_RUNNER_PASSWORD": db.PASSWORDS["qa_runner"]},
        )
        self.addCleanup(self.stop, process)
        with process.stdin:
            json.dump({"root": str(self.root), "addresses": self.addresses, "network": self.network,
                       "label": self.label, "port": db.STAND["port"]}, process.stdin)
        return process

    def stop(self, process):
        if process.poll() is None:
            process.terminate()
            self.assertEqual(process.wait(timeout=20), 0)

    def wait(self, process, condition):
        deadline = time.monotonic() + 35
        while not condition():
            self.assertIsNone(process.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)

    def active(self):
        run, login = self.enqueue()
        process = self.launch()
        self.wait(process, lambda: self.conn.execute("""
            SELECT count(*) FROM qa.attempt_users u JOIN qa.attempts a ON u.attempt_id = a.id
            WHERE a.run_id = %s AND u.revoked_at IS NULL
        """, (run,)).fetchone() == (2,))
        self.wait(process, lambda: len(docker("ps", "-q", "--filter", f"label={self.label}").splitlines()) == 2)
        self.assertEqual(self.conn.execute("SELECT object_id FROM environments.stage_queue() WHERE state = 'held'").fetchone(), (run,))
        return process, run, login

    def assert_done(self, run, status, conclusion):
        self.assertEqual(self.conn.execute("SELECT status, conclusion FROM qa.runs WHERE id = %s", (run,)).fetchone(),
                         (status, conclusion))
        self.assertEqual(self.conn.execute("""
            SELECT scenario_id, status, result FROM qa.attempts WHERE run_id = %s ORDER BY lease_no
        """, (run,)).fetchall(), [("smoke", "finished", "passed"), ("login", status, conclusion)])
        self.assertEqual(self.conn.execute("SELECT * FROM environments.stage_queue()").fetchall(), [])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM qa.attempt_users WHERE revoked_at IS NULL").fetchone(), (0,))
        self.assertEqual(db.run("postgres", "SELECT count(*) FROM access.accounts WHERE state = 'active' AND kind = 'test'"), [(0,)])
        for command in (("ps", "-a"), ("volume", "ls"), ("network", "ls")):
            self.assertEqual(docker(*command, "-q", "--filter", f"label={self.label}"), "")

    def test_terminate(self):
        process, run, _ = self.active()
        self.stop(process)
        self.assert_done(run, "finished", "blocked")

    def test_cancel_and_continue(self):
        process, run, _ = self.active()
        second, _ = self.enqueue("smoke")
        with db.connect("postgres") as conn, conn.transaction():
            conn.execute("""
                INSERT INTO qa.cancellations (run_id, actor, reason)
                SELECT id, jsonb_build_object('id', initiator_id, 'display_name', initiator_name), 'user_cancelled'
                FROM qa.runs WHERE id = %s FOR UPDATE
            """, (run,))
            conn.execute("UPDATE qa.runs SET version = version + 1 WHERE id = %s", (run,))
        self.wait(process, lambda: self.conn.execute("SELECT status FROM qa.runs WHERE id = %s", (second,)).fetchone() == ("finished",))
        self.stop(process)
        self.assert_done(run, "cancelled", None)
        self.assertEqual(self.conn.execute("""
            SELECT conclusion, image IS NOT NULL, playwright IS NOT NULL, chromium IS NOT NULL,
                   observations->0->>'phase', observations->-1->>'phase'
            FROM qa.runs WHERE id = %s
        """, (second,)).fetchone(), ("pass", True, True, True, "before", "after"))

    def test_kill_and_restart(self):
        process, run, _ = self.active()
        process.kill()
        self.assertEqual(process.wait(timeout=5), -9)
        self.assertTrue(docker("ps", "-aq", "--filter", f"label={self.label}"))
        for path in attempt.ATTEMPTS.glob("*/users.json"):
            path.unlink()
        process = self.launch()
        self.wait(process, lambda: self.conn.execute("SELECT status FROM qa.runs WHERE id = %s", (run,)).fetchone() == ("finished",))
        self.stop(process)
        self.assert_done(run, "finished", "blocked")

    def test_expired_owner(self):
        process, run, _ = self.active()
        second, _ = self.enqueue("smoke")
        process.send_signal(signal.SIGSTOP)
        try:
            self.wait(process, lambda: db.run("postgres", """
                SELECT lease_until < clock_timestamp() AND NOT EXISTS (
                    SELECT FROM pg_locks WHERE locktype = 'advisory' AND granted
                ) FROM environments.stage_requests WHERE object_id = %s
            """, (run,)) == [(True,)])
            replacement = self.launch()
            self.wait(replacement, lambda: self.conn.execute(
                "SELECT conclusion FROM qa.runs WHERE id = %s", (second,)
            ).fetchone() == ("pass",))
            self.assert_done(run, "finished", "blocked")
            events = self.conn.execute("SELECT max(event_id) FROM qa.events").fetchone()
        finally:
            process.send_signal(signal.SIGCONT)
        self.assertNotEqual(process.wait(timeout=20), 0)
        self.assertEqual(self.conn.execute("SELECT max(event_id) FROM qa.events").fetchone(), events)
        attempt_id, = self.conn.execute("""
            SELECT id FROM qa.attempts WHERE run_id = %s AND scenario_id = 'login'
        """, (run,)).fetchone()
        self.assertFalse((attempt.ATTEMPTS / attempt_id / "attempt.json").exists())
        self.assert_done(run, "finished", "blocked")
        self.stop(replacement)

    def test_access_revoked(self):
        process, run, login = self.active()
        self.assertEqual(db.set_state(login, "revoke"), "ok")
        self.wait(process, lambda: self.conn.execute("SELECT status FROM qa.runs WHERE id = %s", (run,)).fetchone() == ("cancelled",))
        self.stop(process)
        self.assert_done(run, "cancelled", None)
